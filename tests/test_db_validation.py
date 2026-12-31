"""Проверяем испорченные копии БД, не касаясь ни одной рабочей базы."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from returns.result import Failure, Success

from src import db2, db_admin
from src.db_schema import prepare_database, validate_database
from src.types import InvariantViolation


@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        ("PRAGMA application_id = 123", "application_id"),
        ("PRAGMA user_version = 11", "user_version"),
        ("ALTER TABLE players DROP COLUMN fullname", "players.fullname"),
        ("ALTER TABLE players ADD COLUMN extra TEXT", "players.extra"),
        ("DROP INDEX idx_games_status", "idx_games_status"),
        # Имя и колонки совпадают, но потеряно направление сортировки по времени.
        (
            """DROP INDEX idx_transactions_player_created_at;
               CREATE INDEX idx_transactions_player_created_at
               ON transactions(player_id, created_at)""",
            "idx_transactions_player_created_at",
        ),
        # У UNIQUE те же поля, но при обратном условии индекс не защищает
        # ни одну отмену на все залы. На пустой базе дублей ещё не будет.
        (
            """DROP INDEX idx_game_skips_global;
               CREATE UNIQUE INDEX idx_game_skips_global ON game_skips(game_date)
               WHERE poll_template_id IS NOT NULL""",
            "idx_game_skips_global",
        ),
        (
            """DROP INDEX idx_transactions_refund;
               CREATE INDEX idx_transactions_refund ON transactions(refund_poll_id, player_id)
               WHERE refund_poll_id IS NOT NULL""",
            "idx_transactions_refund",
        ),
        (
            """DROP INDEX idx_transactions_refund;
               CREATE UNIQUE INDEX idx_transactions_refund ON transactions(refund_poll_id, player_id)
               WHERE refund_subscription_id IS NOT NULL""",
            "idx_transactions_refund",
        ),
    ],
    ids=[
        "foreign-file",
        "wrong-version",
        "missing-column",
        "extra-column",
        "missing-index",
        "wrong-sort-order",
        "global-skip-condition",
        "nonunique-refund",
        "refund-condition",
    ],
)
def test_validate_checks_definitions_without_repairing_them(
    test_db: db2.DB, temp_db: Path, damage: str, problem: str
) -> None:
    test_db.conn.executescript(damage)
    before = temp_db.read_bytes()
    with pytest.raises(sqlite3.DatabaseError) as error:
        validate_database(temp_db)
    assert problem in str(error.value)
    assert temp_db.read_bytes() == before


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("INTEGER NOT NULL", "TEXT NOT NULL"),
        ("INTEGER NOT NULL", "INTEGER"),
        ("INTEGER NOT NULL", "INTEGER NOT NULL DEFAULT 1"),
        ("(poll_template_id, user_id)", "(user_id, poll_template_id)"),
        ("ON DELETE CASCADE", "ON DELETE RESTRICT"),
    ],
)
def test_same_column_names_are_not_enough(
    test_db: db2.DB, temp_db: Path, original: str, replacement: str
) -> None:
    # Меняем ровно одно свойство таблицы, сохраняя остальные, включая индекс.
    # Иначе проверка могла бы проходить только из-за пропажи этого индекса.
    conn = test_db.conn
    ddl = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE name = 'poll_subscriptions'"
    ).fetchone()[0]
    assert original in ddl
    conn.execute("DROP TABLE poll_subscriptions")
    conn.execute(ddl.replace(original, replacement, 1))
    conn.execute(
        "CREATE INDEX idx_poll_subscriptions_user_id ON poll_subscriptions(user_id)"
    )
    with pytest.raises(sqlite3.DatabaseError, match="poll_subscriptions"):
        validate_database(temp_db)


def test_cli_reports_integrity_and_broken_links_together(
    test_db: db2.DB, temp_db: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # CHECK и внешние ключи проверяются разными PRAGMA. Создаём нарушения
    # на одном соединении, валидатор открывает файл заново только для чтения.
    test_db.conn.executescript("""
        PRAGMA ignore_check_constraints = ON;
        INSERT INTO players(id, is_guest) VALUES (1, 2);
        PRAGMA foreign_keys = OFF;
        INSERT INTO poll_subscriptions VALUES (999, 1);
    """)
    before = temp_db.read_bytes()
    with pytest.raises(SystemExit) as error:
        db_admin.main(["validate", str(temp_db)])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "integrity_check" in message and "players" in message
    assert "foreign_key_check" in message and "poll_subscriptions" in message
    # При обычном старте и чтении кассы всю историю заново не сканируем.
    with closing(db2.DB(temp_db)) as reopened:
        assert db2.get_fund_balance(reopened) == Success(0)
    assert temp_db.read_bytes() == before


def test_validate_blocks_inconsistent_hall_prices_only_before_deploy(
    test_db: db2.DB, temp_db: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Бесплатная игра допустима и в арендованном зале. Обратная комбинация
    # недопустима даже у выключенного шаблона, который могут включить позже.
    test_db.conn.executescript("""
        INSERT INTO poll_templates(id, name, message, cost, cost_per_game) VALUES
            (1, 'Бесплатный', 'Игра', 0, 0), (2, 'Аренда', 'Игра', 0, 900),
            (3, 'Платный', 'Игра', 150, 1200);
    """)
    validate_database(temp_db)
    test_db.conn.executescript("""
        INSERT INTO poll_templates(id, name, message, cost, cost_per_game, enabled) VALUES
            (4, 'Среда', 'Игра', 150, 0, 1), (5, 'Пятница', 'Игра', 200, 0, 0);
    """)
    before = temp_db.read_bytes()
    with pytest.raises(SystemExit) as error:
        db_admin.main(["validate", str(temp_db)])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "если cost_per_game = 0, то cost тоже должен быть 0" in message
    assert "id=4, Среда, cost=150, cost_per_game=0" in message
    assert "id=5, Пятница, cost=200, cost_per_game=0" in message
    assert "Аренда" not in message
    # Обычное открытие не сканирует тарифы, а валидатор их не исправляет.
    with closing(db2.DB(temp_db)) as reopened:
        assert db2.get_fund_balance(reopened) == Success(0)
    assert temp_db.read_bytes() == before


def test_validate_distinguishes_global_skips_and_refunds_per_player(
    test_db: db2.DB, temp_db: Path
) -> None:
    conn = test_db.conn
    conn.executescript("""
        INSERT INTO poll_templates(id, name, message) VALUES (1, 'Зал', 'Игра');
        INSERT INTO game_skips VALUES ('2025-01-17', NULL), ('2025-01-17', 1);
        INSERT INTO players(id) VALUES (1), (2);
        INSERT INTO transactions(player_id, amount, refund_poll_id) VALUES
            (1, 100, 'game'), (2, 100, 'game'), (1, 100, 'another'),
            (1, 200, NULL), (1, 200, NULL);
    """)
    # Общий пропуск совместим с частным. Деньги за одну игру можно вернуть
    # двум разным игрокам, а обычные пополнения вообще не являются возвратами.
    validate_database(temp_db)
    conn.executescript("""
        DROP INDEX idx_game_skips_global;
        DROP INDEX idx_transactions_refund;
        INSERT INTO game_skips VALUES ('2025-01-17', NULL);
        INSERT INTO transactions(player_id, amount, refund_poll_id) VALUES (1, 50, 'game');
    """)
    # Перед восстановлением индексов важно знать, что данные уже задвоены.
    before = temp_db.read_bytes()
    with pytest.raises(sqlite3.DatabaseError) as error:
        validate_database(temp_db)
    message = str(error.value)
    assert "idx_game_skips_global" in message and "idx_transactions_refund" in message
    # Для разбора вручную нужны номера конфликтующих строк, а не только
    # имена индексов. Строка №2 в обоих случаях не дубль: пропуск относится
    # к конкретному залу, а возврат — к другому игроку.
    assert "дубль game_skips на все залы (rowid): 1, 3" in message
    assert "дубль возврата за игру одному игроку (id проводок): 1, 6" in message
    assert temp_db.read_bytes() == before


@pytest.mark.parametrize("value", [None, "", "1.5", "150руб", "1_000"])
def test_fund_must_be_integer_text_at_validation_and_startup(
    test_db: db2.DB, temp_db: Path, value: str | None
) -> None:
    # None означает отсутствие записи. Среди остальных примеров есть значения,
    # которые SQLite CAST или Python int() молча приняли бы за целое число.
    if value is None:
        test_db.conn.execute("DELETE FROM kv_store WHERE key = 'fund_balance'")
    else:
        test_db.conn.execute(
            "UPDATE kv_store SET value = ? WHERE key = 'fund_balance'", (value,)
        )
    before = temp_db.read_bytes()
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        validate_database(temp_db)
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        db2.DB(temp_db)
    assert temp_db.read_bytes() == before


def test_two_fund_records_are_ambiguous(test_db: db2.DB, temp_db: Path) -> None:
    # При потере первичного ключа обе строки могут быть целочисленными.
    # Выбор первой из них был бы столь же произволен, как подстановка нуля.
    test_db.conn.executescript("""
        DROP TABLE kv_store;
        CREATE TABLE kv_store (key TEXT, value TEXT NOT NULL, updated_at TEXT);
        INSERT INTO kv_store(key, value) VALUES ('fund_balance', '100'), ('fund_balance', '500');
    """)
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        validate_database(temp_db)
    error = db2.get_fund_balance(test_db).failure()
    assert isinstance(error, InvariantViolation) and "fund_balance" in error.detail


def test_validate_includes_committed_wal(test_db: db2.DB, temp_db: Path) -> None:
    # Копирование одного .db здесь дало бы ложный успех: удаление кассы видно
    # другим соединениям, но ещё не перенесено из WAL в основной файл.
    conn = test_db.conn
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    before = temp_db.read_bytes()
    conn.execute("DELETE FROM kv_store WHERE key = 'fund_balance'")
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        validate_database(temp_db)
    assert temp_db.read_bytes() == before


def test_prepare_does_not_publish_fractional_fund(
    baseline_db: Path, tmp_path: Path
) -> None:
    # Для обеих исходных схем остаток повреждён, но SQLite без проблем
    # скопирует его в TEXT. Последняя проверка должна остановить публикацию.
    with closing(sqlite3.connect(baseline_db)) as conn, conn:
        conn.execute("UPDATE kv_store SET value = '12.50' WHERE key = 'fund_balance'")
    before = baseline_db.read_bytes()
    ready = tmp_path / "ready.db"
    with pytest.raises(sqlite3.DatabaseError, match="fund_balance"):
        prepare_database(baseline_db, ready)
    assert not ready.exists()
    assert baseline_db.read_bytes() == before


@pytest.mark.parametrize(
    "damage", ["DELETE FROM kv_store", "UPDATE kv_store SET value = '12.50'"]
)
def test_broken_fund_after_startup_blocks_payments(
    test_db: db2.DB, temp_db: Path, damage: str
) -> None:
    conn = test_db.conn
    conn.execute("INSERT INTO players(id, balance) VALUES (1, -300)")
    conn.execute(
        "INSERT INTO poll_templates(id, name, message) VALUES (1, 'Зал', 'Игра')"
    )
    conn.execute(damage)
    before = temp_db.read_bytes()

    # Файл был исправен при открытии, но теперь нельзя ни показать выдуманный
    # ноль, ни отсчитать от него платёж. Проверяем также сводку для /stats.
    for result in (
        db2.get_fund_balance(test_db),
        db2.get_stats_summary(test_db),
        db2.update_fund_balance(test_db, 300),
        db2.update_player_and_fund_balance_atomic(test_db, 1, 300, "Оплата"),
        db2.record_hall_payment_atomic(test_db, 1, 1, "2025-02", 6000, "Зал"),
    ):
        assert isinstance(result, Failure)
        error = result.failure()
        assert isinstance(error, InvariantViolation) and "fund_balance" in error.detail

    # Баланс игрока и аренда записываются до кассы. Ни один из этих шагов
    # не должен сохраниться при отказе, как и попытка исправить саму кассу.
    assert not conn.in_transaction
    assert (
        conn.execute("SELECT balance FROM players WHERE id = 1").fetchone()[0] == -300
    )
    assert conn.execute("SELECT * FROM hall_payments").fetchall() == []
    assert conn.execute("SELECT * FROM transactions").fetchall() == []
    assert temp_db.read_bytes() == before


def test_json_state_cannot_recreate_the_fund(test_db: db2.DB, temp_db: Path) -> None:
    # Касса хранится рядом с JSON-состоянием в kv_store. Общие функции с
    # default и UPSERT не должны обходить запрет на подстановку нуля.
    test_db.conn.execute("DELETE FROM kv_store WHERE key = 'fund_balance'")
    before = temp_db.read_bytes()
    load = db2.load_state(test_db, "fund_balance", default=0)
    save = db2.save_state(test_db, "fund_balance", 0)
    assert isinstance(load.failure(), InvariantViolation)
    assert isinstance(save.failure(), InvariantViolation)
    assert temp_db.read_bytes() == before


def test_negative_fund_survives_reopening_and_new_payments(
    test_db: db2.DB, temp_db: Path
) -> None:
    # После аренды денег может не хватать. Минус — полноценный остаток,
    # а не повод остановить запуск или начать расчёт заново с нуля.
    assert db2.update_fund_balance(test_db, 2500) == Success(None)
    assert db2.ensure_player(test_db, 1) == Success(None)
    hall = db2.save_poll_template(test_db, {"name": "Зал", "message": "Игра"}).unwrap()
    payment = db2.record_hall_payment_atomic(test_db, 1, hall, "2025-02", 6000, "Зал")
    assert payment == Success(None)
    validate_database(temp_db)
    with closing(db2.DB(temp_db)) as reopened:
        assert db2.get_fund_balance(reopened) == Success(-3500)
    assert db2.update_fund_balance(test_db, 300) == Success(None)
    assert db2.get_fund_balance(test_db) == Success(-3200)
