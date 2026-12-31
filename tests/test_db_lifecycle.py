"""Граница между подготовкой файла оператором и обычной работой бота."""

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from returns.result import Success

from src import db2, db_admin
from src.db_schema import (
    SCHEMA_VERSION,
    create_database,
    open_existing,
    prepare_database,
    validate_database,
)
from src.types import StorageFailure


def test_missing_file_not_recreated_after_startup(
    test_db: db2.DB, temp_db: Path
) -> None:
    temp_db.unlink()
    # Пропажа файла между запросами опасна и после удачной проверки на старте.
    error = db2.insert_player(test_db, 42).failure()
    assert isinstance(error, StorageFailure)
    assert error.sqlite_code == sqlite3.SQLITE_READONLY_DBMOVED
    assert not test_db.conn.in_transaction
    with pytest.raises(sqlite3.OperationalError):
        db2.DB(str(temp_db))
    with pytest.raises(sqlite3.OperationalError):
        validate_database(temp_db)
    assert not temp_db.exists()


def test_create_is_explicit_and_never_overwrites(tmp_path: Path) -> None:
    # Спецсимволы входят в имя, а не в параметры SQLite URI.
    path = tmp_path / "новая #1.db"
    create_database(path)
    validate_database(path)
    with closing(db2.DB(str(path))) as database:
        assert database.conn.execute("PRAGMA user_version").fetchone()[0] == 12
        assert database.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db2.get_fund_balance(database) == Success(0)
        assert db2.update_fund_balance(database, 500) == Success(None)

    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        create_database(path)
    validate_database(path)
    assert path.read_bytes() == before


def test_cli_create_and_validate_do_not_overwrite(tmp_path: Path) -> None:
    path = str(tmp_path / "new.db")
    db_admin.main(["create", path])
    db_admin.main(["validate", path])
    # Скрипт, вызвавший CLI, должен отличить пропущенное создание от успеха.
    with pytest.raises(SystemExit) as error:
        db_admin.main(["create", path])
    assert error.value.code == 1


def test_cli_prepare_writes_to_the_second_path(
    baseline_db: Path, tmp_path: Path
) -> None:
    ready = tmp_path / "ready.db"
    before = baseline_db.read_bytes()
    db_admin.main(["prepare", str(baseline_db), str(ready)])
    db_admin.main(["validate", str(ready)])
    # Проверка старого файла по-прежнему должна остановить запуск скрипта.
    with pytest.raises(SystemExit) as error:
        db_admin.main(["validate", str(baseline_db)])
    assert error.value.code == 1
    assert baseline_db.read_bytes() == before


def test_create_refuses_orphaned_wal(tmp_path: Path) -> None:
    # Даже если самого файла нет, в WAL могли остаться не перенесённые платежи.
    wal = tmp_path / "previous.db-wal"
    wal.write_bytes(b"old journal")
    path = tmp_path / "previous.db"
    with pytest.raises(FileExistsError, match="previous.db-wal"):
        create_database(path)
    assert not path.exists()
    assert wal.read_bytes() == b"old journal"


def test_queries_do_not_repair_a_changed_schema(test_db: db2.DB, temp_db: Path) -> None:
    assert db2.update_fund_balance(test_db, 250) == Success(None)
    test_db.conn.execute("DROP TABLE monthly_poll_votes")
    before = temp_db.read_bytes()
    # Даже рабочая операция с другой таблицей не должна запускать DDL.
    # Пропажа таблицы голосов не означает, что в опросе никто не голосовал.
    with patch("sqlite3.connect", side_effect=AssertionError("Повторное открытие БД")):
        assert db2.get_fund_balance(test_db) == Success(250)
        error = db2.load_monthly_votes(test_db, "poll").failure()
        assert isinstance(error, StorageFailure)
        assert "monthly_poll_votes" in error.detail
    with pytest.raises(sqlite3.DatabaseError, match="monthly_poll_votes"):
        validate_database(temp_db)
    assert temp_db.read_bytes() == before


def test_old_database_requires_explicit_preparation(baseline_db: Path) -> None:
    before = baseline_db.read_bytes()
    # Ни конструктор, ни валидатор не должны менять старую схему.
    with pytest.raises(sqlite3.DatabaseError, match="user_version"):
        db2.DB(str(baseline_db))
    with pytest.raises(sqlite3.DatabaseError, match="user_version"):
        validate_database(baseline_db)
    assert baseline_db.read_bytes() == before


def test_prepare_keeps_source_and_copies_only_game_data(
    baseline_db: Path, baseline_version: int, tmp_path: Path
) -> None:
    with closing(sqlite3.connect(baseline_db)) as source, source:
        if baseline_version == 9:
            source.execute("INSERT INTO messages VALUES (1, -101, 1001, 'Тест', 1)")
        # Старые ID могли встречаться в кнопках или исторических снимках.
        # Даже удалённый последний ID нельзя выдать повторно после переноса.
        source.execute(
            "UPDATE sqlite_sequence SET seq = 50 WHERE name = 'poll_templates'"
        )
    before = baseline_db.read_bytes()
    ready = tmp_path / "ready.db"
    prepare_database(baseline_db, ready)
    validate_database(ready)
    assert baseline_db.read_bytes() == before

    with closing(open_existing(ready)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        # У старых таблиц тип колонки не ограничивал хранимые значения.
        # В копии проверять типы должны все игровые таблицы, а не только players.
        non_strict = conn.execute("""
            SELECT name FROM pragma_table_list
            WHERE schema = 'main' AND name NOT GLOB 'sqlite_*' AND NOT strict
        """).fetchall()
        assert non_strict == []
        assert conn.execute("PRAGMA table_info(messages)").fetchall() == []
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute(
            "INSERT INTO poll_templates(name, message) VALUES ('Новый', 'Игра') RETURNING id"
        ).fetchone() == (51,)

    # Открытие подготовленной БД не должно обнулять балансы.
    with closing(db2.DB(str(ready))) as typed:
        assert db2.get_player_balance(typed, 1001) == Success(-300)
        assert db2.get_fund_balance(typed) == Success(2500)


def test_prepare_never_overwrites_a_file(baseline_db: Path, temp_db: Path) -> None:
    for destination in (baseline_db, temp_db):
        before = destination.read_bytes()
        with pytest.raises(FileExistsError):
            prepare_database(baseline_db, destination)
        assert destination.read_bytes() == before


def test_failed_copy_is_not_published(baseline_db: Path, tmp_path: Path) -> None:
    # Повреждаем последнюю из общих таблиц. Ошибка проявится, когда балансы
    # и журнал уже вставлены, но этот промежуточный файл не должен стать рабочим.
    with closing(sqlite3.connect(baseline_db)) as source, source:
        source.execute("PRAGMA foreign_keys = OFF")
        source.execute(
            "UPDATE monthly_poll_votes SET player_id = 999 WHERE player_id = 1001"
        )
    before = baseline_db.read_bytes()
    ready = tmp_path / "ready.db"
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        prepare_database(baseline_db, ready)
    assert not ready.exists()
    assert baseline_db.read_bytes() == before


def test_prepare_does_not_replace_missing_fund_with_zero(
    baseline_db: Path, tmp_path: Path
) -> None:
    # Начальный ноль относится только к create: при переносе мы не знаем,
    # сколько денег было в кассе, если в источнике нет записи об остатке.
    with closing(sqlite3.connect(baseline_db)) as source, source:
        source.execute("DELETE FROM kv_store WHERE key = 'fund_balance'")
    ready = tmp_path / "ready.db"
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        prepare_database(baseline_db, ready)
    assert not ready.exists()


@pytest.mark.parametrize("version", [0, 99])
def test_prepare_rejects_unknown_versions(tmp_path: Path, version: int) -> None:
    source = tmp_path / "unknown.db"
    with closing(sqlite3.connect(source)) as conn:
        conn.execute(f"PRAGMA user_version = {version}")
    ready = tmp_path / "ready.db"
    with pytest.raises(sqlite3.DatabaseError, match="исходная версия"):
        prepare_database(source, ready)
    assert not ready.exists()
