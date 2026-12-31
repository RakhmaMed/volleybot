"""История списаний для расчёта возврата без обработчиков и Telegram."""

from contextlib import closing

import pytest
from returns.result import Failure, Success

from src import db2
from src.types import InvalidData, NotFound, StorageFailure

# Остаток при делении 851 рубля достанется первому залу. ID намеренно
# идут не по возрастанию, чтобы обнаружить сортировку ключей при записи.
COMBO = (
    '{"3": {"games": 4, "excluded": ["2025-01-03"]}, "1": {"games": 4, "excluded": []}}'
)
DESCRIPTION = "Абонемент: Пятница, Понедельник (2025-01)"


def test_debit_preserves_snapshot_order_and_does_not_change_fund(
    test_db: db2.DB,
) -> None:
    db2.insert_player(test_db, 42).unwrap()
    db2.update_fund_balance(test_db, 1000).unwrap()
    assert db2.update_player_and_transaction_atomic(
        test_db, 42, -851, DESCRIPTION, subscription_json=COMBO
    ) == Success(None)
    # Следующая операция без снимка не должна ни скопировать разбивку,
    # ни заменить её у исходного списания. Проверяем уже сохранённые данные.
    assert db2.update_player_and_transaction_atomic(
        test_db, 42, 100, "Восстановление"
    ) == Success(None)
    with closing(db2.DB(test_db.path)) as reopened:
        assert db2.get_player_balance(reopened, 42) == Success(-751)
        assert db2.get_fund_balance(reopened) == Success(1000)
        rows = reopened.conn.execute(
            "SELECT player_id, amount, description, subscription_json "
            "FROM transactions ORDER BY id"
        )
        assert [tuple(row) for row in rows] == [
            (42, -851, DESCRIPTION, COMBO),
            (42, 100, "Восстановление", None),
        ]


def test_missing_player_cannot_leave_a_subscription_entry(test_db: db2.DB) -> None:
    # Без изменения баланса строка истории стала бы основанием для возврата
    # денег, которые в действительности не списывались.
    result = db2.update_player_and_transaction_atomic(
        test_db, 42, -851, DESCRIPTION, subscription_json=COMBO
    )
    assert result == Failure(NotFound("player", 42))
    assert test_db.conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 0


@pytest.mark.parametrize(
    "snapshot",
    [
        "{",
        "null",
        "{}",
        '{"зал":{"games":4,"excluded":[]}}',
        '{"3":{"games":4,"excluded":[]},"3":{"games":1,"excluded":[]}}',
        '{"3":{"games":true,"excluded":[]}}',
        '{"3":{"games":0,"excluded":[]}}',
        '{"3":{"games":4,"excluded":"2025-01-03"}}',
        '{"3":{"games":4,"excluded":["2025-02-29"]}}',
    ],
)
def test_bad_snapshot_cannot_create_debt_or_be_read_as_legacy(
    test_db: db2.DB, snapshot: str
) -> None:
    # Число игр служит делителем, а пропуск даты исключения добавит лишний
    # возврат. Даже JSON true не является одной оплаченной игрой.
    db2.insert_player(test_db, 42).unwrap()
    error = db2.update_player_and_transaction_atomic(
        test_db, 42, -851, DESCRIPTION, subscription_json=snapshot
    ).failure()
    assert isinstance(error, InvalidData) and error.field == "subscription_json"
    assert db2.get_player_balance(test_db, 42) == Success(0)
    assert test_db.conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 0

    # Имитируем повреждение уже сохранённого снимка после корректной строки.
    # Нельзя выдать частичный расчёт или считать, что снимка не было вовсе.
    test_db.conn.executemany(
        "INSERT INTO transactions(id, player_id, amount, description, subscription_json) "
        "VALUES (?, 42, -851, ?, ?)",
        [(10, DESCRIPTION, COMBO), (11, DESCRIPTION, snapshot)],
    )
    error = db2.get_cancellation_charges(test_db, "game", 3, "2025-01").failure()
    assert isinstance(error, InvalidData)
    assert error.field == "transactions[11].subscription_json"
    assert not test_db.conn.in_transaction


def test_refunds_are_grouped_by_original_debit_and_hall(test_db: db2.DB) -> None:
    # Один игрок дважды купил абонемент на январь. Даже если он не записался
    # на игру, расчёт должен увидеть обе покупки, а не выбрать одну за него.
    # Возврат без ссылки на покупку и пополнение не уменьшают остаток комбо.
    test_db.conn.executescript("""
        INSERT INTO players(id) VALUES (42);
        INSERT INTO poll_templates(id, name, message) VALUES
            (1, 'Понедельник', 'Игра'), (3, 'Пятница', 'Игра');
        INSERT INTO transactions(id, player_id, amount, description) VALUES
            (10, 42, -850, 'Абонемент: Пятница, Понедельник (2025-01)'),
            (11, 42, -500, 'Абонемент: Пятница (2025-01)'),
            (12, 42, -500, 'Абонемент: Пятница (2025-02)'),
            (13, 42,  500, 'Абонемент: Пятница (2025-01)'),
            (14, 42, -150, 'Зал: Пятница (2025-01)');
        INSERT INTO transactions(
            player_id, amount, poll_template_id, refund_poll_id, refund_subscription_id
        ) VALUES
            (42, 106, 3, 'fri-10', 10), (42, 107, 3, 'fri-17', 10),
            (42, 100, 1, 'mon-13', 10), (42, 125, 3, 'fri-24', 11),
            (42,  90, NULL, 'old-hall', 10), (42, 150, 3, 'single', NULL);
    """)
    # Для удалённого зала NULL означает только проводки без ID, не все залы.
    for hall, expected in (
        (3, [(10, 850, 2, 213), (11, 500, 1, 125)]),
        (1, [(10, 850, 1, 100), (11, 500, 0, 0)]),
        (None, [(10, 850, 1, 90), (11, 500, 0, 0)]),
    ):
        participants, charges = db2.get_cancellation_charges(
            test_db, "game", hall, "2025-01"
        ).unwrap()
        assert participants == []
        assert [
            (c["id"], c["paid"], c["previous_games"], c["returned"]) for c in charges
        ] == expected


def test_read_does_not_mix_participants_and_later_refunds(test_db: db2.DB) -> None:
    # В WAL второе соединение может завершить возврат между двумя SELECT.
    # Увидеть его должен только следующий запрос, а не уже начатый расчёт.
    assert test_db.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db2.insert_player(test_db, 42).unwrap()
    db2.update_player_and_transaction_atomic(test_db, 42, -851, DESCRIPTION).unwrap()
    with closing(db2.DB(test_db.path)) as writer:
        writer.conn.execute("PRAGMA busy_timeout = 0")

        def refund_before_second_read(sql: str) -> None:
            if "FROM transactions" in sql:
                writer.conn.execute(
                    "INSERT INTO transactions(player_id, amount, refund_poll_id, refund_subscription_id) "
                    "VALUES (42, 106, 'fri-10', 1)"
                )

        test_db.conn.set_trace_callback(refund_before_second_read)
        try:
            _, before = db2.get_cancellation_charges(
                test_db, "game", None, "2025-01"
            ).unwrap()
        finally:
            test_db.conn.set_trace_callback(None)

    _, after = db2.get_cancellation_charges(test_db, "game", None, "2025-01").unwrap()
    assert (before[0]["previous_games"], before[0]["returned"]) == (0, 0)
    assert (after[0]["previous_games"], after[0]["returned"]) == (1, 106)


def test_invalid_lookup_is_not_an_empty_charge_history(test_db: db2.DB) -> None:
    # Маска LIKE с непроверенным месяцем могла бы собрать покупки за весь год,
    # а True в SQLite выбрал бы возвраты за зал 1.
    for hall_id, month, field in ((True, "2025-01", "hall_id"), (1, "2025-%", "month")):
        error = db2.get_cancellation_charges(test_db, "game", hall_id, month).failure()
        assert isinstance(error, InvalidData) and error.field == field

    # Сбой второго SELECT не даёт права вернуть только первый список.
    test_db.conn.execute("ALTER TABLE transactions RENAME TO unavailable_transactions")
    error = db2.get_cancellation_charges(test_db, "game", 1, "2025-01").failure()
    assert isinstance(error, StorageFailure)
    assert error.operation == "get_cancellation_charges"
    assert not test_db.conn.in_transaction
