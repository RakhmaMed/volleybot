"""Применение готового расчёта возвратов без сервисов и Telegram."""

import sqlite3

import pytest
from returns.result import Failure, Success

from src import db2
from src.types import (
    AlreadyExists,
    GameRefund,
    InvalidData,
    InvariantViolation,
    NotFound,
    StorageFailure,
)

DAY = "2025-01-17"
GAMES = ("001", "second")
SINGLE = GameRefund("001", 1, 150)
SUBSCRIPTION = GameRefund("second", 2, 106, 10)


@pytest.fixture
def games_db(test_db: db2.DB) -> db2.DB:
    # Две игры на одну дату. В первой дата ещё не сохранена, а зал уже
    # переименован. Второй игрок оплатил комбо и не записывался на игру.
    # Возврат по той же покупке за первый зал не уменьшает долю второго.
    test_db.conn.executescript("""
        INSERT INTO players(id, balance) VALUES (1, -150), (2, -744);
        INSERT INTO poll_templates(id, name, message) VALUES
            (1, 'Новое название', 'Игра'), (2, 'Второй', 'Игра');
        INSERT INTO games(
            poll_id, kind, status, poll_template_id, poll_name_snapshot,
            question_snapshot, chat_id, poll_message_id, opened_at, game_date
        ) VALUES
            ('001', 'regular', 'closed', 1, 'Первый', 'Игра', -1, 1, '2025-01-16', NULL),
            ('second', 'regular', 'closed', 2, 'Второй', 'Игра', -1, 2, '2025-01-16', '2025-01-17'),
            ('next', 'regular', 'closed', 2, 'Второй', 'Игра', -1, 3, '2025-01-23', '2025-01-24'),
            ('open', 'regular', 'open', 1, 'Первый', 'Игра', -1, 4, '2025-01-16', '2025-01-17'),
            ('monthly', 'monthly_subscription', 'closed', NULL, 'Месяц', 'Опрос', -1, 5, '2024-12-30', NULL);
        INSERT INTO game_participants(
            game_poll_id, player_id, roster_bucket, sort_order, charge_source, charged_amount
        ) VALUES ('001', 1, 'main', 1, 'single_game', 150);
        INSERT INTO transactions(id, player_id, amount, description) VALUES
            (10, 2, -850, 'Абонемент: Первый, Второй (2025-01)'),
            (11, 1, -150, 'Зал: Первый (17.01.2025)');
        INSERT INTO transactions(
            player_id, amount, poll_template_id, refund_poll_id, refund_subscription_id
        ) VALUES (2, 106, 1, 'earlier', 10);
    """)
    return test_db


@pytest.mark.parametrize(
    "step",
    [
        "UPDATE ON games WHEN NEW.poll_id = 'second'",
        "INSERT ON transactions WHEN NEW.refund_poll_id = 'second'",
        "UPDATE ON players WHEN NEW.id = 2",
        "INSERT ON game_skips",
    ],
)
def test_bulk_refund_rolls_back_every_step_and_can_be_retried(
    games_db: db2.DB, step: str
) -> None:
    # AFTER с RAISE(FAIL) оставляет изменения в текущей транзакции. Сбой
    # на второй игре или последнем исключении должен откатить даже первую
    # проводку, установку даты у старой игры и изменение счётчика проводок.
    conn = games_db.conn
    before = list(conn.iterdump())
    conn.execute(f"""
        CREATE TEMP TRIGGER fail_step AFTER {step}
        BEGIN SELECT RAISE(FAIL, 'сбой возврата'); END
    """)
    error = db2.refund_closed_games_atomic(
        games_db, DAY, None, GAMES, (SINGLE, SUBSCRIPTION)
    ).failure()
    assert isinstance(error, StorageFailure)
    assert error.operation == "refund_closed_games_atomic"
    assert error.sqlite_code == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert not conn.in_transaction
    assert list(conn.iterdump()) == before
    conn.execute("DROP TRIGGER fail_step")
    assert db2.refund_closed_games_atomic(
        games_db, DAY, None, GAMES, (SINGLE, SUBSCRIPTION)
    ) == Success(None)
    assert db2.get_player_balance(games_db, 1) == Success(0)
    assert db2.get_player_balance(games_db, 2) == Success(-638)
    assert db2.get_game_skips(games_db) == Success([(DAY, None)])


def test_existing_global_skip_does_not_replace_a_refund(games_db: db2.DB) -> None:
    # Исключение могли записать отдельно. Оно не подтверждает зачисление.
    # Зал и название для каждой проводки берём из самой игры, не из команды
    # на все залы и не из текущего шаблона с новым названием.
    db2.add_game_skip(games_db, DAY).unwrap()
    db2.refund_closed_games_atomic(
        games_db, DAY, None, GAMES, (SINGLE, SUBSCRIPTION)
    ).unwrap()
    assert db2.get_game_skips(games_db) == Success([(DAY, None)])
    rows = games_db.conn.execute("""
        SELECT refund_poll_id, player_id, amount, refund_subscription_id,
               poll_template_id, poll_name_snapshot, description
        FROM transactions WHERE refund_poll_id IN ('001', 'second') ORDER BY id
    """)
    assert [tuple(row) for row in rows] == [
        (
            "001",
            1,
            150,
            None,
            1,
            "Первый",
            "Возврат: Первый (2025-01-17), разовая игра",
        ),
        ("second", 2, 106, 10, 2, "Второй", "Возврат: Второй (2025-01-17), абонемент"),
    ]
    for poll_id in GAMES:
        game = db2.get_game(games_db, poll_id).unwrap()
        assert (game["status"], game["game_date"]) == ("cancelled", DAY)
    assert db2.get_game(games_db, "open").unwrap()["status"] == "open"


def test_stale_subscription_refund_needs_a_new_calculation(games_db: db2.DB) -> None:
    # Оба расчёта сделаны до первого подтверждения. После него за второй
    # зал уже вернули 106, и на следующую пятницу приходится 107, а не 106.
    day = "2025-01-24"
    stale = GameRefund("next", 2, 106, 10)
    db2.refund_closed_games_atomic(
        games_db, DAY, 2, ("second",), (SUBSCRIPTION,)
    ).unwrap()
    before = list(games_db.conn.iterdump())
    error = db2.refund_closed_games_atomic(
        games_db, day, 2, ("next",), (stale,)
    ).failure()
    assert isinstance(error, InvariantViolation)
    assert "предыдущих возвратов" in error.detail
    assert list(games_db.conn.iterdump()) == before
    updated = GameRefund("next", 2, 107, 10, previously_returned=106)
    db2.refund_closed_games_atomic(games_db, day, 2, ("next",), (updated,)).unwrap()
    assert db2.get_player_balance(games_db, 2) == Success(-531)
    _, charges = db2.get_cancellation_charges(games_db, "next", 2, "2025-01").unwrap()
    assert (charges[0]["previous_games"], charges[0]["returned"]) == (2, 213)


def test_duplicate_player_refund_rolls_back_the_whole_plan(games_db: db2.DB) -> None:
    # Дубль в одном расчёте проходит проверку статуса игры только один раз.
    # Защита по паре опрос и игрок должна отменить и первое зачисление.
    before = list(games_db.conn.iterdump())
    result = db2.refund_closed_games_atomic(
        games_db, DAY, 1, ("001",), (SINGLE, SINGLE)
    )
    assert result == Failure(AlreadyExists("refund", ("001", 1)))
    assert list(games_db.conn.iterdump()) == before


@pytest.mark.parametrize("other", ["open", "monthly", "next", "missing"])
def test_ineligible_second_game_leaves_the_first_closed(
    games_db: db2.DB, other: str
) -> None:
    # Открытую игру, месячный опрос и игру за другую дату нельзя отменить
    # вместе с первой. Отсутствующий опрос отличаем от изменившегося.
    before = list(games_db.conn.iterdump())
    error = db2.refund_closed_games_atomic(
        games_db, DAY, None, ("001", other), (SINGLE,)
    ).failure()
    if other == "missing":
        assert error == NotFound("game", other)
    else:
        assert isinstance(error, InvariantViolation)
    assert list(games_db.conn.iterdump()) == before


def test_cancel_without_credits_only_affects_selected_hall(games_db: db2.DB) -> None:
    # Пустой список возвратов допустим, например если игра не входила
    # в оплаченные дни. Но без игр нельзя создавать исключение или
    # отменять игру соседнего зала вместо указанного.
    before = list(games_db.conn.iterdump())
    empty = db2.refund_closed_games_atomic(games_db, DAY, 1, (), ()).failure()
    assert isinstance(empty, InvalidData) and empty.field == "poll_ids"
    error = db2.refund_closed_games_atomic(games_db, DAY, 1, ("second",), ()).failure()
    assert isinstance(error, InvariantViolation)
    assert list(games_db.conn.iterdump()) == before
    db2.refund_closed_games_atomic(games_db, DAY, 2, ("second",), ()).unwrap()
    assert db2.get_game(games_db, "second").unwrap()["status"] == "cancelled"
    assert db2.get_game(games_db, "001").unwrap()["status"] == "closed"
    assert db2.get_game_skips(games_db) == Success([(DAY, 2)])
    assert db2.get_player_balance(games_db, 2) == Success(-744)


@pytest.mark.parametrize(
    "invalid",
    [
        GameRefund("next", 2, 106, 10),
        GameRefund("second", 2, 0, 10),
        GameRefund("second", 2, -106, 10),
        GameRefund("second", 2, True, 10),
        GameRefund("second", 2, 106, 10, previously_returned=False),
    ],
)
def test_invalid_second_refund_reverts_first_credit(
    games_db: db2.DB, invalid: GameRefund
) -> None:
    # Игра вне расчёта и некорректная сумма не должны приводить ни к
    # частичному зачислению, ни к исключению из расписания. bool не рубли.
    before = list(games_db.conn.iterdump())
    error = db2.refund_closed_games_atomic(
        games_db, DAY, None, GAMES, (SINGLE, invalid)
    ).failure()
    assert isinstance(error, InvalidData)
    assert list(games_db.conn.iterdump()) == before


@pytest.mark.parametrize("debit", [10, 11, 999])
def test_subscription_must_reference_the_players_original_debit(
    games_db: db2.DB, debit: int
) -> None:
    # У игрока 1 нет покупки абонемента: 10 принадлежит другому игроку,
    # 11 было разовым списанием, а 999 отсутствует в истории.
    before = list(games_db.conn.iterdump())
    refund = GameRefund("second", 1, 106, debit)
    result = db2.refund_closed_games_atomic(games_db, DAY, 2, ("second",), (refund,))
    assert result == Failure(NotFound("subscription", debit))
    assert list(games_db.conn.iterdump()) == before
