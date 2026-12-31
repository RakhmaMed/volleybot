"""Снимки открытой SQLite и очистка копий без запуска Telegram."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import pytest
from returns.result import Success

from src import db2
from src.db_schema import validate_database
from src.types import InvalidData, InvariantViolation, StorageFailure


class TestDatabaseBackups:
    def test_backup_rejects_an_open_write_without_finishing_it(
        self, test_db: db2.DB
    ) -> None:
        # backup() стал бы ждать свою же запись. Проверяем отказ до открытия
        # назначения, чтобы регрессия не заблокировала и сам тест.
        conn = test_db.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT INTO players(id) VALUES (1)")
            with patch("sqlite3.connect", side_effect=AssertionError("Открыта копия")):
                error = db2.create_backup(test_db, "preview").failure()
            assert isinstance(error, InvariantViolation)
            assert "внутри транзакции" in error.detail
            assert conn.in_transaction
            assert db2.get_player_balance(test_db, 1) == Success(0)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        assert db2.get_all_players(test_db) == Success([])
        assert not (test_db.path.parent / "backups").exists()

    def test_restore_snapshot_includes_wal_but_not_later_payments(
        self, test_db: db2.DB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Платёж пока есть только в WAL. Копирование основного файла вместо
        # Connection.backup потеряло бы одновременно игрока, кассу и проводку.
        conn = test_db.conn
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        before = test_db.path.read_bytes()
        db2.insert_player(test_db, 42).unwrap()
        db2.update_player_and_fund_balance_atomic(test_db, 42, 300, "Оплата").unwrap()
        db2.save_state(test_db, "test_key", {"value": 1}).unwrap()
        assert test_db.path.read_bytes() == before

        # Путь уже выбран при старте. Разрешено открыть только назначение,
        # даже если после запуска изменилось окружение бота.
        other = tmp_path / "other" / "another.db"
        monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(other))
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            backup = db2.create_backup(test_db, " ../Отчёт зала/1 ").unwrap()
        connect.assert_called_once()
        assert connect.call_args.args[0] != test_db.path
        assert not other.parent.exists()
        assert not conn.in_transaction
        assert backup.parent == tmp_path / "backups"
        assert backup.name.endswith("_отчёт_зала_1.sqlite3")
        assert list(backup.parent.iterdir()) == [backup]

        db2.update_player_and_fund_balance_atomic(test_db, 42, 50, "Доплата").unwrap()
        db2.save_state(test_db, "test_key", {"value": 2}).unwrap()
        # Восстанавливаем только опубликованный снимок в отдельный файл.
        # Рядом с ним не будет ни исходной БД, ни её журналов под тем же именем.
        restored = copyfile(backup, tmp_path / "restored.db")
        validate_database(restored)
        with closing(db2.DB(restored)) as database:
            assert db2.get_player_balance(database, 42) == Success(300)
            assert db2.get_fund_balance(database) == Success(300)
            assert db2.load_state(database, "test_key") == Success({"value": 1})
            rows = database.conn.execute("SELECT player_id, amount FROM transactions")
            assert [tuple(row) for row in rows] == [(42, 300)]
        assert db2.get_fund_balance(test_db) == Success(350)

    def test_same_name_cannot_overwrite_a_previous_snapshot(
        self, test_db: db2.DB
    ) -> None:
        # Совпадают и причина, и время. Вторую операцию нельзя считать успешной
        # за счёт старой копии или заменять в ней состояние до первого платежа.
        with patch("src.db2.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
            backup = db2.create_backup(test_db, "startup").unwrap()
            original = backup.read_bytes()
            db2.update_fund_balance(test_db, 500).unwrap()
            error = db2.create_backup(test_db, "startup").failure()
        assert isinstance(error, StorageFailure)
        assert backup.read_bytes() == original
        assert list(backup.parent.iterdir()) == [backup]

    def test_sqlite_failure_closes_target_and_discards_partial_file(
        self, test_db: db2.DB
    ) -> None:
        # Настоящий SQLite откажет именно в записи страниц, а не при открытии.
        # После отказа нельзя оставлять пустой файл среди пригодных снимков.
        connect = sqlite3.connect
        targets: list[sqlite3.Connection] = []

        def open_readonly(path: Path) -> sqlite3.Connection:
            target = connect(path.as_uri() + "?mode=ro", uri=True)
            targets.append(target)
            return target

        with patch("sqlite3.connect", side_effect=open_readonly):
            error = db2.create_backup(test_db, "shutdown").failure()
        assert isinstance(error, StorageFailure)
        assert error.operation == "create_backup"
        assert error.sqlite_code == sqlite3.SQLITE_READONLY
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            targets[0].execute("SELECT 1")
        assert list((test_db.path.parent / "backups").iterdir()) == []
        assert db2.get_fund_balance(test_db) == Success(0)

    def test_failed_publication_leaves_no_temporary_files(
        self, test_db: db2.DB
    ) -> None:
        # Даже после успешного копирования SQLite имя может оказаться недоступно.
        # Операция не должна вернуть путь к файлу, который не опубликован.
        with patch("os.link", side_effect=PermissionError("нет права на запись")):
            error = db2.create_backup(test_db, "shutdown").failure()
        assert isinstance(error, StorageFailure)
        assert error.operation == "create_backup" and error.sqlite_code is None
        assert "нет права на запись" in error.detail
        assert list((test_db.path.parent / "backups").iterdir()) == []

    def test_closed_connection_is_not_reopened_for_backup(
        self, test_db: db2.DB
    ) -> None:
        # Файл всё ещё доступен, но после закрытия соединения фоновая задача
        # не должна самостоятельно открывать источник и продолжать работу.
        test_db.close()
        with patch("sqlite3.connect", side_effect=AssertionError("Повторное открытие")):
            error = db2.create_backup(test_db, "shutdown").failure()
        assert isinstance(error, StorageFailure)
        assert error.operation == "create_backup" and "closed" in error.detail

    def test_missing_source_does_not_recreate_storage(self, test_db: db2.DB) -> None:
        # На Linux соединение остаётся открытым после удаления файла. Нельзя
        # сообщить об успешной копии на томе, с которого исчезла рабочая БД.
        test_db.path.unlink()
        error = db2.create_backup(test_db, "shutdown").failure()
        assert isinstance(error, StorageFailure) and str(test_db.path) in error.detail
        assert not test_db.path.exists()
        assert not (test_db.path.parent / "backups").exists()

    def test_misplaced_file_blocks_both_operations(self, test_db: db2.DB) -> None:
        # Файл на месте каталога не равнозначен отсутствию старых копий.
        directory = test_db.path.parent / "backups"
        directory.write_text("данные", encoding="utf-8")
        create = db2.create_backup(test_db, "startup").failure()
        cleanup = db2.cleanup_old_backups(test_db.path).failure()
        assert (
            isinstance(create, StorageFailure) and create.operation == "create_backup"
        )
        assert isinstance(cleanup, StorageFailure)
        assert cleanup.operation == "cleanup_old_backups"
        assert directory.read_text(encoding="utf-8") == "данные"

    def test_cleanup_old_backups_removes_only_expired_files(
        self, temp_db: Path
    ) -> None:
        now = datetime(2026, 2, 12, 12, tzinfo=UTC)
        directory = temp_db.parent / "backups"
        assert db2.cleanup_old_backups(temp_db, now=now) == Success(0)
        assert not directory.exists()
        directory.mkdir()
        # Ровно десять дней ещё не просрочка. Проверяем mtime, а не имя файла,
        # и не разрешаем удалять каталоги и ссылки с расширением копии.
        for name, days in [
            ("old.sqlite3", 11),
            ("limit.sqlite3", 10),
            ("new.sqlite3", 5),
            ("other.db", 15),
        ]:
            path = directory / name
            path.touch()
            mtime = (now - timedelta(days=days)).timestamp()
            os.utime(path, (mtime, mtime))
        (directory / "link.sqlite3").symlink_to(directory / "other.db")
        (directory / "nested.sqlite3").mkdir()
        # APScheduler запускает эту функцию в рабочем потоке без соединения.
        with (
            patch("sqlite3.connect", side_effect=AssertionError("Открытие SQLite")),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            job = pool.submit(db2.cleanup_old_backups, temp_db, now=now)
            assert job.result(timeout=5) == Success(1)
        assert {p.name for p in directory.iterdir()} == {
            "limit.sqlite3",
            "new.sqlite3",
            "other.db",
            "link.sqlite3",
            "nested.sqlite3",
        }

    def test_cleanup_reports_failed_deletion(self, temp_db: Path) -> None:
        # Проблема с правами не должна выглядеть как успех с нулём удалений.
        path = temp_db.parent / "backups" / "old.sqlite3"
        path.parent.mkdir()
        path.touch()
        os.utime(path, (0, 0))
        with patch.object(Path, "unlink", side_effect=PermissionError("нет доступа")):
            error = db2.cleanup_old_backups(temp_db).failure()
        assert isinstance(error, StorageFailure)
        assert (
            error.operation == "cleanup_old_backups" and "нет доступа" in error.detail
        )
        assert path.exists()

    def test_cleanup_requires_an_unambiguous_cutoff(self, temp_db: Path) -> None:
        # Одна и та же дата без часового пояса дала бы разные наборы удаляемых
        # файлов на машине разработчика и на сервере. Не угадываем зону по ОС.
        now = datetime(2026, 2, 12, 12)
        error = db2.cleanup_old_backups(temp_db, now=now).failure()
        assert isinstance(error, InvalidData) and error.field == "now"

    @pytest.mark.parametrize("days", [-1, True])
    def test_invalid_retention_cannot_purge_backups(
        self, temp_db: Path, days: int
    ) -> None:
        # Отрицательный срок сдвинул бы границу в будущее, а True стал бы
        # одним днём. В обоих случаях нельзя приступать к удалению.
        path = temp_db.parent / "backups" / "old.sqlite3"
        path.parent.mkdir()
        path.touch()
        os.utime(path, (0, 0))
        error = db2.cleanup_old_backups(temp_db, retention_days=days).failure()
        assert isinstance(error, InvalidData) and error.field == "retention_days"
        assert path.exists()
