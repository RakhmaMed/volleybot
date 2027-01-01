"""Эталоны поведения рабочего API на копиях исходных баз v9 и v10."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from returns.result import Failure, Success

from src import db2
from src.db_schema import prepare_database
from src.types import (
    AlreadyExists,
    DBResult,
    GamePollStatsSummary,
    GameRefund,
    GameSkips,
    InvariantViolation,
)

# Чтение и применение готового плана не требуют загрузки сервисов Telegram.
lazy from src import poll
lazy from src.services import PollService
lazy from src.services.game_cancellation import plan_cancellation


@pytest.fixture
def temp_db(tmp_path: Path, baseline_db: Path) -> Path:
    # Во всех сценариях бот видит только результат явной подготовки.
    # Источник никогда не передаём обработчикам, даже на время запуска.
    path = tmp_path / "ready.db"
    prepare_database(baseline_db, path)
    return path


def balances(test_db: db2.DB) -> dict[int, int]:
    players = db2.get_all_players(test_db).unwrap()
    return {player["id"]: player["balance"] for player in players}


def history(test_db: db2.DB) -> list[tuple[int, int, str, int | None]]:
    # Порядок проводок задаёт id, а не время: две операции могут пройти за секунду.
    rows = test_db.conn.execute(
        "SELECT player_id, amount, description, poll_template_id "
        "FROM transactions ORDER BY id"
    )
    return [(uid, amount, description, hall) for uid, amount, description, hall in rows]


def test_reopen_preserves_money_and_game_history(
    baseline_version: int, test_db: db2.DB
) -> None:
    """Второй запуск не пересоздаёт данные и не считает возврат пополнением."""
    # Только в v10 Карине уже вернули 106 ₽ за 10 января.
    karina = 106 if baseline_version == 10 else 0
    with closing(db2.DB(test_db.path)) as reopened:
        assert balances(reopened) == {1001: -300, 1002: -150, 1003: karina, 1004: 0}
    # Проверяем и старые ID: к списанию №11 привязаны возвраты абонемента.
    entries = test_db.conn.execute("""
        SELECT id, player_id, amount, refund_poll_id, refund_subscription_id
        FROM transactions ORDER BY id
    """).fetchall()
    prior_refund = [(13, 1003, 106, "fri-10", 11)] if baseline_version == 10 else []
    assert [tuple(row) for row in entries] == [
        (10, 1003, 850, None, None),
        (11, 1003, -850, None, None),
        (12, 1002, -6000, None, None),
        *prior_refund,
        (14, 1001, -150, None, None),
        (15, 1002, -150, None, None),
    ]
    expected: GamePollStatsSummary = {
        "fund_balance": 2500,
        "topups_sum": 850,
        "hall_payments_sum": 6000,
        "games_count": 1,
        "monthly_polls": 1,
        "unique_players": 4,
        "avg_interest": 4,
        "avg_main": 2,
        "subscription_uses": 1,
        "single_game_charges": 2,
        "single_game_sum": 300,
    }
    assert db2.get_stats_summary(test_db) == Success(expected)
    # Пополнение было в декабре. Январский возврат в v10 положительный,
    # но не меняет кассу ни в общем отчёте, ни при фильтрации по месяцу.
    assert db2.get_stats_summary(test_db, "2025-01").unwrap()["topups_sum"] == 0

    # Одних итоговых сумм недостаточно: резерв оплатил игру, а гость
    # в ожидании не должен стать участником или получить долг.
    rows = test_db.conn.execute("""
        SELECT player_id, roster_bucket, sort_order, charge_source,
               charged_amount, balance_before, balance_after
        FROM game_participants WHERE game_poll_id = 'fri-17' ORDER BY sort_order
    """).fetchall()
    assert [tuple(row) for row in rows] == [
        (1003, "main", 1, "subscription", 0, None, None),
        (1001, "main", 2, "single_game", 150, -150, -300),
        (1002, "reserve", 3, "single_game", 150, 0, -150),
        (1004, "booked", 4, "none", 0, None, None),
    ]
    # В статистике резерва должны совпасть место в составе, списание и баланс.
    player = db2.get_player_stats(test_db, 1002, "2025-01").unwrap()
    assert (player["reserve_count"], player["single_game_sum"], player["balance"]) == (
        1,
        150,
        -150,
    )

    assert db2.count_player_regular_participations(test_db, 1002).unwrap() == 1
    assert db2.count_player_regular_participations(test_db, 1004).unwrap() == 0


def test_find_games_by_moscow_date_and_subscription_month(
    test_db: db2.DB, baseline_version: int
) -> None:
    # В v9 обе пятницы нужно получить из расписания, в v10 даты сохранены.
    # Чтение не должно исправлять старые записи или включать уже отменённую
    # игру 10 января из v10 в повторный расчёт возвратов.
    for day, poll_id, status in (
        ("2025-01-17", "fri-17", "closed"),
        ("2025-01-31", "fri-31", "open"),
    ):
        games = db2.get_regular_games_for_date(test_db, day, 3).unwrap()
        assert [(g["poll_id"], g["game_date"], g["status"]) for g in games] == [
            (poll_id, day, status)
        ]
        stored = db2.get_game(test_db, poll_id).unwrap()
        assert stored["game_date"] == (None if baseline_version == 9 else day)
    assert db2.get_regular_games_for_date(test_db, "2025-01-10") == Success([])

    # 30 января открыли сразу два опроса, но обычная игра только 31 января,
    # а месячный опрос относится уже к февралю.
    assert db2.get_regular_games_for_date(test_db, "2025-01-30") == Success([])
    assert db2.get_monthly_game_by_target_month(test_db, "2025-01") == Success(None)
    monthly = db2.get_monthly_game_by_target_month(test_db, "2025-02").unwrap()
    assert monthly is not None and monthly["poll_id"] == "feb"


@pytest.fixture
def restored_polls(test_db: db2.DB) -> PollService:
    service = PollService(test_db)
    service.load_persisted_state()
    return service


def test_restore_open_polls(test_db: db2.DB, restored_polls: PollService) -> None:
    # В v9 дата игры ещё не записана. Обе схемы должны восстановить одинаковые
    # опросы и порядок голосов до чтения профилей и построения состава.
    games = db2.get_open_games(test_db).unwrap()
    assert [game["poll_id"] for game in games] == ["fri-31", "feb"]
    assert list(restored_polls.get_all_polls()) == ["fri-31", "feb"]
    regular = restored_polls.get_poll_data("fri-31")
    assert regular is not None and regular.game_date == "2025-01-31"
    assert regular.subs == [1003]  # В старом poll_state ошибочно осталась Алиса.
    assert [v.id for v in regular.yes_voters] == [1004, 1001, 1003, 1002]

    # Февральский опрос открыли в январе. Индекс 2 означает просмотр результата,
    # а не бесплатную среду: порядок вариантов хранится вместе с опросом.
    monthly = restored_polls.get_poll_data("feb")
    assert monthly is not None and monthly.target_month == "2025-02"
    assert monthly.option_poll_names == ["Понедельник", "Пятница", None]
    assert monthly.monthly_votes == {1001: [0], 1002: [2], 1003: [0, 1]}


def test_restore_open_polls_and_roster(
    test_db: db2.DB, restored_polls: PollService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Восстанавливаем реальный состав из голосов, профилей и актуальных подписок."""
    regular = restored_polls.get_poll_data("fri-31")
    assert regular is not None

    # Первым голосовал гость, а Карина — только третьей, но в период приоритета.
    # Уменьшаем лимиты, чтобы увидеть все три части списка на четырёх голосах.
    monkeypatch.setattr(poll, "MAX_PLAYERS", 2)
    monkeypatch.setattr(poll, "RESERVE_PLAYERS", 1)
    now = datetime(2025, 1, 30, 12, tzinfo=UTC)
    roster = poll.build_regular_poll_roster(test_db, regular, now)
    assert [(e.player_id, e.roster_bucket, e.sort_order) for e in roster.entries] == [
        (1003, "main", 1),
        (1001, "main", 2),
        (1002, "reserve", 3),
        (1004, "booked", 4),
    ]
    assert roster.entries[0].rendered_name == "⭐️🏐 Карина (@karina)"
    assert roster.entries[-1].is_guest


async def test_close_restored_regular_poll_once(
    test_db: db2.DB,
    restored_polls: PollService,
    mock_bot: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    baseline_version: int,
) -> None:
    # В кэше подписчиком ошибочно была Алиса. Одинаковый состав на v9 и v10
    # должен списать с неё и резервного Бориса, не затронув абонемент Карины,
    # её прежний возврат и гостя в ожидании.
    monkeypatch.setattr(poll, "MAX_PLAYERS", 2)
    monkeypatch.setattr(poll, "RESERVE_PLAYERS", 1)
    mock_bot.send_message.return_value.message_id = 33
    assert await restored_polls.close_poll(mock_bot, "fri-31") is True
    assert balances(test_db) == {
        1001: -450,
        1002: -300,
        1003: 106 if baseline_version == 10 else 0,
        1004: 0,
    }
    assert db2.get_fund_balance(test_db) == Success(2500)
    rows = test_db.conn.execute("""
        SELECT player_id, roster_bucket, charge_source, charged_amount
        FROM game_participants WHERE game_poll_id = 'fri-31' ORDER BY sort_order
    """)
    assert [tuple(row) for row in rows] == [
        (1003, "main", "subscription", 0),
        (1001, "main", "single_game", 150),
        (1002, "reserve", "single_game", 150),
        (1004, "booked", "none", 0),
    ]
    # При рестарте остаются только февральские голоса. Повтор старой задачи
    # не имеет права ни списывать снова, ни публиковать ещё один список.
    restarted = PollService(test_db)
    restarted.load_persisted_state()
    assert list(restarted.get_all_polls()) == ["feb"]
    assert restarted.get_all_polls()["feb"].monthly_votes == {
        1001: [0],
        1002: [2],
        1003: [0, 1],
    }
    mock_bot.reset_mock()
    assert await restarted.close_poll(mock_bot, "fri-31") is False
    mock_bot.stop_poll.assert_not_awaited()
    mock_bot.send_message.assert_not_awaited()
    charges = test_db.conn.execute("""
        SELECT player_id, amount, poll_template_id, poll_name_snapshot
        FROM transactions WHERE id > 15 ORDER BY id
    """)
    assert [tuple(row) for row in charges] == [
        (1001, -150, 3, "Пятница"),
        (1002, -150, 3, "Пятница"),
    ]


def test_pay_and_restore_have_different_effects_on_fund(test_db: db2.DB) -> None:
    """Обе операции гасят долг, но деньги в кассу поступают только при /pay."""
    before = balances(test_db)
    previous = history(test_db)
    pay = db2.update_player_and_fund_balance_atomic(test_db, 1001, 300, "Оплата")
    assert pay == Success(None)
    assert balances(test_db) == before | {1001: 0}
    assert db2.get_fund_balance(test_db) == Success(2800)
    assert history(test_db) == previous + [(1001, 300, "Оплата", None)]

    restore = db2.update_player_and_transaction_atomic(
        test_db, 1002, 150, "Восстановление"
    )
    assert restore == Success(None)
    assert balances(test_db) == before | {1001: 0, 1002: 0}
    assert db2.get_fund_balance(test_db) == Success(2800)
    assert history(test_db) == previous + [
        (1001, 300, "Оплата", None),
        (1002, 150, "Восстановление", None),
    ]


def test_subscription_is_added_only_once_to_the_selected_hall(test_db: db2.DB) -> None:
    """Повтор /subs не создаёт дубль и не меняет абонементы на другие дни."""
    assert db2.add_poll_subscription(test_db, 3, 1002) == Success(None)
    assert db2.add_poll_subscription(test_db, 3, 1002) == Failure(
        AlreadyExists("poll_subscription", (3, 1002))
    )
    subscriptions = {
        hall["name"]: sorted(hall["subs"])
        for hall in db2.get_poll_templates(test_db).unwrap()
    }
    assert subscriptions == {
        "Понедельник": [1001, 1003],
        "Среда": [],
        "Пятница": [1002, 1003],
    }


def test_hall_rent_is_charged_once_per_month(test_db: db2.DB) -> None:
    """Январь уже оплачен. За четыре понедельника февраля платим один раз."""

    def pay_rent(month: str) -> DBResult[None]:
        return db2.record_hall_payment_atomic(
            test_db, 1002, 1, month, 6000, "Понедельник"
        )

    before = balances(test_db)
    previous = history(test_db)
    assert pay_rent("2025-01") == Failure(AlreadyExists("hall_payment", (1, "2025-01")))
    assert db2.get_fund_balance(test_db) == Success(2500)
    assert pay_rent("2025-02") == Success(None)
    assert pay_rent("2025-02") == Failure(AlreadyExists("hall_payment", (1, "2025-02")))
    unpaid = db2.get_unpaid_halls(test_db, "2025-02").unwrap()
    assert [hall["name"] for hall in unpaid] == ["Пятница"]
    assert db2.get_fund_balance(test_db) == Success(-3500)
    assert (
        balances(test_db) == before
    )  # У администратора в журнале расход, но не личный долг.
    assert history(test_db) == previous + [
        (1002, -6000, "Оплата зала: Понедельник (2025-02)", 1)
    ]


def test_cancellation_charges_use_original_debit_and_hall_refunds(
    test_db: db2.DB, baseline_version: int
) -> None:
    # Абонемент на январь списан в декабре. Порядок участия не совпадает
    # с ID игроков: резерв тоже заплатил, а гость в ожидании не заплатил.
    participants, subscriptions = db2.get_cancellation_charges(
        test_db, "fri-17", 3, "2025-01"
    ).unwrap()
    assert [
        (p["player_id"], p["charged_amount"], p["charge_source"], p["is_subscriber"])
        for p in participants
    ] == [
        (1001, 150, "single_game", False),
        (1002, 150, "single_game", False),
        (1003, 0, "subscription", True),
        (1004, 0, "none", False),
    ]
    assert participants[2]["is_subscriber"] is True
    # В v9 разбивки ещё нет. В v10 3 января уже исключено из стоимости,
    # а 106 рублей за 10 января вернули именно по списанию 11 за пятницу.
    snapshot = (
        '{"1":{"games":4,"excluded":[]},"3":{"games":4,"excluded":["2025-01-03"]}}'
    )
    assert subscriptions == [
        {
            "id": 11,
            "player_id": 1003,
            "paid": 850,
            "description": "Абонемент: Понедельник, Пятница (2025-01)",
            "subscription_json": snapshot if baseline_version == 10 else None,
            "previous_games": 1 if baseline_version == 10 else 0,
            "returned": 106 if baseline_version == 10 else 0,
        }
    ]


@pytest.fixture
def january_refunds(baseline_version: int) -> tuple[GameRefund, ...]:
    # В v9 доля пятницы 425 рублей делится на пять пятниц. В v10 оплачены
    # четыре пятницы: за две отмены положено 213, из них 106 уже вернули.
    share = (
        GameRefund("fri-17", 1003, 85, 11)
        if baseline_version == 9
        else GameRefund("fri-17", 1003, 107, 11, previously_returned=106)
    )
    return GameRefund("fri-17", 1001, 150), GameRefund("fri-17", 1002, 150), share


def test_cancellation_uses_the_original_subscription(
    test_db: db2.DB, baseline_version: int, january_refunds: tuple[GameRefund, ...]
) -> None:
    """Расчёт сервиса должен совпасть с эталоном и учесть уже применённую отмену."""
    day = "2025-01-17"
    plan = plan_cancellation(test_db, day, 3)
    assert plan is not None and plan.manual_count == 0
    assert plan.legacy_count == (1 if baseline_version == 9 else 0)
    assert plan.refunds == january_refunds
    db2.refund_closed_games_atomic(test_db, day, 3, ("fri-17",), plan.refunds).unwrap()
    assert plan_cancellation(test_db, day, 3) is None


def test_refund_applies_once_without_changing_fund_or_rent(
    test_db: db2.DB, baseline_version: int, january_refunds: tuple[GameRefund, ...]
) -> None:
    # Готовый расчёт применяем без импорта сервиса и Telegram. В v9 дата
    # впервые фиксируется при отмене, а в v10 сохраняется предыдущий возврат.
    day = "2025-01-17"
    expected_balance = 85 if baseline_version == 9 else 213
    skips: GameSkips = (
        [] if baseline_version == 9 else [("2025-01-03", None), ("2025-01-10", 3)]
    )
    assert db2.get_game_skips(test_db) == Success(skips)
    rent = test_db.conn.execute("SELECT * FROM hall_payments ORDER BY id").fetchall()
    assert db2.refund_closed_games_atomic(
        test_db, day, 3, ("fri-17",), january_refunds
    ) == Success(None)
    assert not test_db.conn.in_transaction
    error = db2.refund_closed_games_atomic(
        test_db, day, 3, ("fri-17",), january_refunds
    ).failure()
    assert isinstance(error, InvariantViolation)
    assert (
        test_db.conn.execute("SELECT * FROM hall_payments ORDER BY id").fetchall()
        == rent
    )
    # Положительные проводки возврата не входят в сумму пополнений.
    assert db2.get_stats_summary(test_db).unwrap()["topups_sum"] == 850
    game = db2.get_game(test_db, "fri-17").unwrap()
    assert (game["status"], game["game_date"]) == ("cancelled", day)
    assert balances(test_db) == {1001: -150, 1002: 0, 1003: expected_balance, 1004: 0}
    assert db2.get_fund_balance(test_db) == Success(2500)
    assert db2.get_game_skips(test_db) == Success([*skips, (day, 3)])
    refunds = test_db.conn.execute("""
        SELECT player_id, amount, refund_subscription_id FROM transactions
        WHERE refund_poll_id = 'fri-17' ORDER BY player_id
    """).fetchall()
    assert [tuple(row) for row in refunds] == [
        (1001, 150, None),
        (1002, 150, None),
        (1003, 85 if baseline_version == 9 else 107, 11),
    ]
