"""Границы чтения и записи через функциональный интерфейс БД."""

import sqlite3
from asyncio import CancelledError
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from returns.result import Failure, Success

from src import db2
from src.db2 import (
    DB,
    add_transaction,
    get_fund_balance,
    insert_player,
    load_state,
    save_state,
    update_fund_balance,
)
from src.db_fund import read_fund_balance
from src.types import (
    ConstraintKind,
    ConstraintViolation,
    DBResult,
    InvalidData,
    InvariantViolation,
    NotFound,
    StorageFailure,
)


def test_save_state_stores_json_serialized_value(test_db: DB) -> None:
    value = {"players": [1, 2], "enabled": True}

    result = save_state(test_db, "bot_state", value)
    assert result == Success(None)
    result = load_state(test_db, "bot_state")
    assert result.unwrap() == value


def test_save_state_updates_existing_key(test_db: DB) -> None:
    assert save_state(test_db, "bot_state", {"version": 1}) == Success(None)

    result = save_state(test_db, "bot_state", {"version": 2})
    assert result == Success(None)
    result = load_state(test_db, "bot_state")
    assert result.unwrap() == {"version": 2}


def test_save_state_returns_failure_for_non_json_serializable_value(test_db: DB) -> None:
    error = save_state(test_db, "bot_state", {"invalid": object()}).failure()

    assert isinstance(error, InvalidData)
    assert error.detail == "Object of type object is not JSON serializable"
    count = test_db.conn.execute("SELECT COUNT(*) FROM kv_store").fetchone()[0]
    assert count == 1 # we always have the "fund_balance" key

def test_load_state_returns_default_for_nonexistent_key(test_db: DB) -> None:
    result = load_state(test_db, "nonexistent_key")
    assert result.unwrap() is None

def test_load_state_returns_default_for_nonexistent_key_with_default(test_db: DB) -> None:
    result = load_state(test_db, "nonexistent_key", default=42)
    assert result.unwrap() == 42


def test_result_returning_operations_commit(test_db: DB) -> None:
    """Отдельные записи в историю платежей и кассу завершают свои транзакции."""
    assert insert_player(test_db, 1) == Success(None)
    assert add_transaction(test_db, 1, 100, "Пополнение") == Success(None)
    assert update_fund_balance(test_db, 100) == Success(None)
    assert get_fund_balance(test_db) == Success(100)

    assert not test_db.conn.in_transaction

    transaction_count = test_db.conn.execute(
        "SELECT COUNT(*) FROM transactions"
    ).fetchone()[0]
    assert transaction_count == 1


@pytest.fixture
def boundaries(test_db: DB) -> list[str]:
    # Наблюдаем команды самого SQLite: in_transaction после возврата не отличает
    # простой SELECT от лишнего BEGIN IMMEDIATE с последующим COMMIT.
    commands: list[str] = []

    def trace(sql: str) -> None:
        statement = sql.strip().upper()
        if statement.startswith(
            ("BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE")
        ):
            commands.append(statement)

    test_db.conn.set_trace_callback(trace)
    return commands


def test_single_selects_need_no_transaction(test_db: DB, boundaries: list[str]) -> None:
    insert_player(test_db, 1).unwrap()
    assert boundaries == ["BEGIN IMMEDIATE", "COMMIT"]
    boundaries.clear()

    # JOIN внутри одного запроса тоже видит один снимок. Отсутствие игры
    # даёт доменный отказ, но не повод выполнять ROLLBACK при чтении.
    load_state(test_db, "bot_state").unwrap()
    db2.get_all_players(test_db).unwrap()
    db2.get_players_with_balance(test_db).unwrap()
    db2.get_player_balance(test_db, 1).unwrap()
    db2.get_player_info(test_db, 1).unwrap()
    db2.get_guest_players(test_db).unwrap()
    db2.find_player_by_name(test_db, "User").unwrap()
    get_fund_balance(test_db).unwrap()
    db2.load_monthly_votes(test_db, "poll").unwrap()
    assert db2.get_game(test_db, "poll") == Failure(NotFound("game", "poll"))
    db2.get_open_games(test_db).unwrap()
    db2.get_open_game_by_template_id(test_db, 1).unwrap()
    db2.get_open_monthly_game(test_db).unwrap()
    db2.count_player_regular_participations(test_db, 1).unwrap()
    assert boundaries == []


def test_multi_query_reads_use_deferred_snapshots(
    test_db: DB, boundaries: list[str]
) -> None:
    # Даже без данных о залах и играх каждый отчёт должен дочитать связанные
    # таблицы в одном снимке, не резервируя право записи.
    db2.get_poll_templates(test_db).unwrap()
    db2.get_unpaid_halls(test_db, "2026-02").unwrap()
    db2.get_single_game_income_stats(test_db, before_month="2026-02").unwrap()
    db2.get_stats_summary(test_db).unwrap()
    db2.get_poll_stats(test_db, 1).unwrap()
    charges = db2.get_cancellation_charges(test_db, "poll", 1, "2026-02").unwrap()
    assert charges == ([], [])
    assert db2.get_player_stats(test_db, 1) == Failure(NotFound("player", 1))
    assert boundaries == ["BEGIN DEFERRED", "COMMIT"] * 6 + [
        "BEGIN DEFERRED",
        "ROLLBACK",
    ]
    assert not test_db.conn.in_transaction


def test_summary_cannot_mix_history_and_fund_from_different_payments(
    test_db: DB, temp_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # WAL разрешает второму соединению завершить платёж во время чтения.
    # Вставляем его точно между чтением истории и кассы, без потоков и задержек.
    assert test_db.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    insert_player(test_db, 1).unwrap()
    with closing(DB(str(temp_db))) as writer, monkeypatch.context() as patch:
        writer.conn.execute("PRAGMA busy_timeout=0")

        def pay_before_reading_fund(conn: sqlite3.Connection) -> int:
            result = db2.update_player_and_fund_balance_atomic(writer, 1, 300, "Оплата")
            assert result == Success(None)
            return read_fund_balance(conn)

        patch.setattr(db2, "read_fund_balance", pay_before_reading_fund)
        before = db2.get_stats_summary(test_db).unwrap()

    after = db2.get_stats_summary(test_db).unwrap()
    assert (before["topups_sum"], before["fund_balance"]) == (0, 0)
    assert (after["topups_sum"], after["fund_balance"]) == (300, 300)


def test_reads_never_finish_the_callers_transaction(
    test_db: DB, boundaries: list[str]
) -> None:
    # Только владелец вправе решить судьбу незавершённой записи. Проверяем
    # и успешное чтение своего изменения, и ошибку кассы в обоих видах чтения.
    conn = test_db.conn
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO players(id, balance) VALUES (1, 300)")
    assert db2.get_player_balance(test_db, 1) == Success(300)
    assert db2.get_player_stats(test_db, 1).unwrap()["balance"] == 300
    conn.execute("DELETE FROM kv_store WHERE key = 'fund_balance'")
    assert isinstance(get_fund_balance(test_db).failure(), InvariantViolation)
    assert isinstance(db2.get_stats_summary(test_db).failure(), InvariantViolation)
    assert boundaries == ["BEGIN IMMEDIATE"]
    assert conn.in_transaction
    conn.execute("ROLLBACK")
    assert db2.get_player_balance(test_db, 1) == Failure(NotFound("player", 1))
    assert get_fund_balance(test_db) == Success(0)


def test_shared_connection_rejects_foreign_thread(test_db: DB) -> None:
    # Намеренно обращаемся не из потока владельца. Отключение check_same_thread
    # скрыло бы ошибку планировщика и разрешило конкурировать за одну транзакцию.
    with ThreadPoolExecutor(max_workers=1) as pool:
        call = pool.submit(get_fund_balance, test_db)
        error = call.result(timeout=5).failure()
    assert isinstance(error, StorageFailure)
    assert error.operation == "get_fund_balance" and "thread" in error.detail
    assert get_fund_balance(test_db) == Success(0)


def test_rejected_nested_write_leaves_the_owners_decision_intact(
    test_db: DB, boundaries: list[str]
) -> None:
    # Владелец видит свою запись даже после отказа вложенной операции.
    # Он может вернуть другую причину отказа, не потеряв контроль над откатом.
    def operation() -> DBResult[None]:
        test_db.conn.execute("INSERT INTO players(id, balance) VALUES (1, 300)")
        error = db2.update_player_balance(test_db, 1, 100).failure()
        assert isinstance(error, InvariantViolation)
        assert db2.get_player_balance(test_db, 1) == Success(300)
        assert test_db.conn.in_transaction
        return Failure(NotFound("player", 2))

    result = db2.run_transaction(test_db, operation_name="pay", operation=operation)
    assert result == Failure(NotFound("player", 2))
    assert boundaries == ["BEGIN IMMEDIATE", "ROLLBACK"]
    assert db2.get_player_balance(test_db, 1) == Failure(NotFound("player", 1))
    assert not test_db.conn.in_transaction


def test_nested_write_is_rejected_and_owner_rolls_back_failure(
    test_db: DB, boundaries: list[str]
) -> None:
    def operation() -> DBResult[None]:
        test_db.conn.execute("INSERT INTO players(id) VALUES (1)")
        result = update_fund_balance(test_db, 300)
        # Вложенная операция не должна ни изменить кассу, ни отменить первый
        # шаг. Откат произойдёт только при передаче Failure владельцу.
        assert get_fund_balance(test_db) == Success(0)
        assert db2.get_player_balance(test_db, 1) == Success(0)
        assert boundaries == ["BEGIN IMMEDIATE"]
        return result

    result = db2.run_transaction(test_db, operation_name="pay", operation=operation)
    assert isinstance(result.failure(), InvariantViolation)
    assert boundaries == ["BEGIN IMMEDIATE", "ROLLBACK"]
    assert db2.get_all_players(test_db) == Success([])


@pytest.mark.parametrize("error", [KeyError("balance"), CancelledError()])
def test_unexpected_read_error_aborts_write_without_masking_exception(
    test_db: DB, error: BaseException
) -> None:
    # Ошибка кода и отмена задачи не являются отказом SQLite. После отката
    # вызывающий код должен получить именно исходное исключение, не Failure.
    @db2.query
    def broken_read(db: DB) -> DBResult[None]:
        raise error

    @db2.transactional
    def write(db: DB) -> DBResult[None]:
        db.conn.execute("INSERT INTO players(id) VALUES (1)")
        return broken_read(db)

    with pytest.raises(type(error)) as caught:
        write(test_db)
    assert caught.value is error
    assert not test_db.conn.in_transaction
    assert db2.get_all_players(test_db) == Success([])


def test_cleanup_of_closed_connection_preserves_original_error(test_db: DB) -> None:
    # Даже проверка in_transaction у закрытого соединения вызывает ProgrammingError.
    # При аварийном выходе она не должна скрывать причину остановки операции.
    def operation() -> DBResult[None]:
        test_db.close()
        raise RuntimeError("ошибка расчёта")

    with pytest.raises(RuntimeError, match="ошибка расчёта"):
        db2.run_transaction(test_db, operation_name="pay", operation=operation)


def test_busy_writer_allows_reads_but_prevents_starting_another_write(
    test_db: DB, temp_db: Path, boundaries: list[str]
) -> None:
    # Второе соединение зарезервировало запись, но не подтвердило пополнение.
    # Читатели видят прежнюю сумму. При отказе BEGIN своей транзакции ещё нет,
    # поэтому не должно быть ни вызова операции, ни попытки отката.
    test_db.conn.execute("PRAGMA busy_timeout=0")
    with closing(sqlite3.connect(temp_db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE kv_store SET value = '300' WHERE key = 'fund_balance'")
        assert get_fund_balance(test_db) == Success(0)
        assert db2.get_stats_summary(test_db).unwrap()["fund_balance"] == 0

        def unexpected_write() -> DBResult[None]:
            pytest.fail("Запись началась без успешного BEGIN")

        error = db2.run_transaction(
            test_db, operation_name="pay", operation=unexpected_write
        ).failure()
        assert isinstance(error, StorageFailure)
        assert error.sqlite_code == sqlite3.SQLITE_BUSY
        assert boundaries == ["BEGIN DEFERRED", "COMMIT", "BEGIN IMMEDIATE"]
        assert not test_db.conn.in_transaction


def test_commit_error_rolls_back_deferred_foreign_key(
    test_db: DB, boundaries: list[str]
) -> None:
    # Игрока нет, но проверка связи отложена. INSERT успешен, поэтому без
    # обработки ошибки самого COMMIT в соединении останется незавершённая запись.
    test_db.conn.execute("PRAGMA defer_foreign_keys=ON")
    error = add_transaction(test_db, 1, 300, "Оплата").failure()
    assert isinstance(error, ConstraintViolation)
    assert error.kind == ConstraintKind.FOREIGN_KEY
    assert error.operation == "add_transaction"
    assert boundaries == ["BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"]
    assert not test_db.conn.in_transaction
    assert test_db.conn.execute("SELECT * FROM transactions").fetchall() == []


@pytest.mark.parametrize(
    ("payment", "step"),
    [
        ("player", "UPDATE ON players"),
        ("player", "UPDATE ON kv_store"),
        ("player", "INSERT ON transactions"),
        ("subscription", "UPDATE ON players"),
        ("subscription", "INSERT ON transactions"),
        ("hall", "INSERT ON hall_payments"),
        ("hall", "UPDATE ON kv_store"),
        ("hall", "INSERT ON transactions"),
    ],
)
def test_payment_rolls_back_every_step(
    test_db: DB, payment: str, step: str, boundaries: list[str]
) -> None:
    conn = test_db.conn
    conn.execute("INSERT INTO players(id, balance) VALUES (1, -300)")
    conn.execute(
        "INSERT INTO poll_templates(id, name, message) VALUES (1, 'Зал', 'Игра')"
    )
    update_fund_balance(test_db, 1000).unwrap()
    boundaries.clear()
    # AFTER с RAISE(FAIL) оставляет даже изменение сбойного шага внутри
    # транзакции. От частичного платежа защищает только откат всей операции.
    conn.execute(f"""
        CREATE TEMP TRIGGER fail_step AFTER {step}
        BEGIN SELECT RAISE(FAIL, 'сбой платежа'); END
    """)
    if payment == "player":
        result = db2.update_player_and_fund_balance_atomic(test_db, 1, 300, "Оплата")
    elif payment == "subscription":
        # При сбое записи снимка нельзя оставить долг без исходной проводки:
        # для такого абонемента впоследствии не удастся рассчитать возврат.
        result = db2.update_player_and_transaction_atomic(
            test_db,
            1,
            -500,
            "Абонемент: Зал (2026-02)",
            subscription_json='{"1":{"games":4,"excluded":[]}}',
        )
    else:
        result = db2.record_hall_payment_atomic(test_db, 1, 1, "2026-02", 600, "Зал")
    error = result.failure()
    assert isinstance(error, StorageFailure)
    assert error.sqlite_code == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert boundaries == ["BEGIN IMMEDIATE", "ROLLBACK"]
    assert not conn.in_transaction
    assert db2.get_player_balance(test_db, 1) == Success(-300)
    assert get_fund_balance(test_db) == Success(1000)
    assert conn.execute("SELECT * FROM hall_payments").fetchall() == []
    assert conn.execute("SELECT * FROM transactions").fetchall() == []
