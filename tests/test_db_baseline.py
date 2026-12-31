"""Эталоны поведения рабочего API на копиях исходных баз v9 и v10."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from src import db, db2, poll
from src.db_schema import prepare_database
from src.services import PollService
from src.services.game_cancellation import plan_cancellation
from src.types import GamePollStatsSummary, GameRefund


@pytest.fixture
def temp_db(tmp_path: Path, baseline_db: Path) -> Path:
    # Во всех сценариях бот видит только результат явной подготовки.
    # Источник никогда не передаём обработчикам, даже на время запуска.
    path = tmp_path / "ready.db"
    prepare_database(baseline_db, path)
    return path


def balances() -> dict[int, int]:
    return {player["id"]: player["balance"] for player in db.get_all_players()}


def history() -> list[tuple[int, int, str, int | None]]:
    # Порядок проводок задаёт id, а не время: две операции могут пройти за секунду.
    with db._connect() as conn:
        return conn.execute(
            "SELECT player_id, amount, description, poll_template_id "
            "FROM transactions ORDER BY id"
        ).fetchall()


def test_reopen_preserves_money_and_game_history(
    baseline_version: int, test_db: db2.DB
) -> None:
    """Второй запуск не пересоздаёт данные и не считает возврат пополнением."""
    db.init_db()
    db.init_db()
    # Только в v10 Карине уже вернули 106 ₽ за 10 января.
    karina = 106 if baseline_version == 10 else 0
    assert balances() == {1001: -300, 1002: -150, 1003: karina, 1004: 0}
    # Проверяем и старые ID: к списанию №11 привязаны возвраты абонемента.
    with db._connect() as conn:
        entries = conn.execute("""
            SELECT id, player_id, amount, refund_poll_id, refund_subscription_id
            FROM transactions ORDER BY id
        """).fetchall()
    prior_refund = [(13, 1003, 106, "fri-10", 11)] if baseline_version == 10 else []
    assert entries == [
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
    assert db.get_stats_summary() == expected
    assert db2.get_stats_summary(test_db).unwrap() == expected
    # Пополнение было в декабре. Январский возврат в v10 положительный,
    # но не меняет кассу ни в общем отчёте, ни при фильтрации по месяцу.
    assert db2.get_stats_summary(test_db, "2025-01").unwrap()["topups_sum"] == 0

    # Одних итоговых сумм недостаточно: резерв оплатил игру, а гость
    # в ожидании не должен стать участником или получить долг.
    with db._connect() as conn:
        rows = conn.execute("""
            SELECT player_id, roster_bucket, sort_order, charge_source,
                   charged_amount, balance_before, balance_after
            FROM game_participants WHERE game_poll_id = 'fri-17' ORDER BY sort_order
        """).fetchall()
    assert rows == [
        (1003, "main", 1, "subscription", 0, None, None),
        (1001, "main", 2, "single_game", 150, -150, -300),
        (1002, "reserve", 3, "single_game", 150, 0, -150),
        (1004, "booked", 4, "none", 0, None, None),
    ]
    assert db.count_player_regular_participations(1002) == 1
    assert db.count_player_regular_participations(1004) == 0
    assert db2.count_player_regular_participations(test_db, 1002).unwrap() == 1
    assert db2.count_player_regular_participations(test_db, 1004).unwrap() == 0


def test_restore_open_polls_and_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Восстанавливаем реальный состав из голосов, профилей и актуальных подписок."""
    service = PollService()
    service.load_persisted_state()
    assert [game["poll_id"] for game in db.get_open_games()] == ["fri-31", "feb"]
    regular = service.get_poll_data("fri-31")
    assert regular is not None and regular.game_date == "2025-01-31"
    assert regular.subs == [1003]  # В старом poll_state ошибочно осталась Алиса.

    # Первым голосовал гость, а Карина — только третьей, но в период приоритета.
    # Уменьшаем лимиты, чтобы увидеть все три части списка на четырёх голосах.
    monkeypatch.setattr(poll, "MAX_PLAYERS", 2)
    monkeypatch.setattr(poll, "RESERVE_PLAYERS", 1)
    now = datetime(2025, 1, 30, 12, tzinfo=UTC)
    roster = poll.build_regular_poll_roster(regular, now)
    assert [(e.player_id, e.roster_bucket, e.sort_order) for e in roster.entries] == [
        (1003, "main", 1),
        (1001, "main", 2),
        (1002, "reserve", 3),
        (1004, "booked", 4),
    ]
    assert roster.entries[0].rendered_name == "⭐️🏐 Карина (@karina)"
    assert roster.entries[-1].is_guest

    # Февральский опрос открыли в январе. Индекс 2 означает просмотр результата,
    # а не бесплатную среду: порядок вариантов хранится вместе с опросом.
    monthly = service.get_poll_data("feb")
    assert monthly is not None and monthly.target_month == "2025-02"
    assert monthly.option_poll_names == ["Понедельник", "Пятница", None]
    assert monthly.monthly_votes == {1001: [0], 1002: [2], 1003: [0, 1]}


def test_pay_and_restore_have_different_effects_on_fund() -> None:
    """Обе операции гасят долг, но деньги в кассу поступают только при /pay."""
    before = balances()
    previous = history()
    assert db.update_player_and_fund_balance_atomic(1001, 300, "Оплата")
    assert balances() == before | {1001: 0}
    assert db.get_fund_balance() == 2800
    assert history() == previous + [(1001, 300, "Оплата", None)]

    assert db.update_player_and_transaction_atomic(1002, 150, "Восстановление")
    assert balances() == before | {1001: 0, 1002: 0}
    assert db.get_fund_balance() == 2800
    assert history() == previous + [
        (1001, 300, "Оплата", None),
        (1002, 150, "Восстановление", None),
    ]


def test_subscription_is_added_only_once_to_the_selected_hall() -> None:
    """Повтор /subs не создаёт дубль и не меняет абонементы на другие дни."""
    assert db.add_poll_subscription(3, 1002) == "success"
    assert db.add_poll_subscription(3, 1002) == "duplicate"
    subscriptions = {
        hall["name"]: sorted(hall.get("subs", [])) for hall in db.get_poll_templates()
    }
    assert subscriptions == {
        "Понедельник": [1001, 1003],
        "Среда": [],
        "Пятница": [1002, 1003],
    }


def test_hall_rent_is_charged_once_per_month() -> None:
    """Январь уже оплачен. За четыре понедельника февраля платим один раз."""

    def pay_rent(month: str) -> str:
        return db.record_hall_payment_atomic(1002, 1, month, 6000, "Понедельник")

    before = balances()
    previous = history()
    assert pay_rent("2025-01") == "duplicate"
    assert db.get_fund_balance() == 2500
    assert pay_rent("2025-02") == "success"
    assert pay_rent("2025-02") == "duplicate"
    assert [hall["name"] for hall in db.get_unpaid_halls("2025-02")] == ["Пятница"]
    assert db.get_fund_balance() == -3500
    assert balances() == before  # У администратора в журнале расход, но не личный долг.
    assert history() == previous + [
        (1002, -6000, "Оплата зала: Понедельник (2025-02)", 1)
    ]


def test_cancellation_uses_the_original_subscription(baseline_version: int) -> None:
    """Отмена 17 января: два разовых возврата и доля абонемента из списания №11."""
    day = "2025-01-17"
    plan = plan_cancellation(day, 3)
    assert plan is not None and plan.manual_count == 0
    if baseline_version == 9:
        # Без снимка календаря доля пятницы 425 ₽ делится на пять пятниц.
        share = GameRefund("fri-17", 1003, 85, 11)
        expected_balance = 85
        skips = []
        assert plan.legacy_count == 1
    else:
        # Из четырёх оплаченных пятниц это вторая отмена. За две положено
        # 213 ₽, из них 106 ₽ за 10 января уже вернули по тому же списанию.
        share = GameRefund("fri-17", 1003, 107, 11, previously_returned=106)
        expected_balance = 213
        skips = [("2025-01-03", None), ("2025-01-10", 3)]
        assert plan.legacy_count == 0
    assert plan.refunds == (
        GameRefund("fri-17", 1001, 150),
        GameRefund("fri-17", 1002, 150),
        share,
    )
    assert db.get_game_skips() == skips

    db.refund_closed_games_atomic(day, 3, ("fri-17",), plan.refunds)
    # Повторное подтверждение того же расчёта не должно удвоить проводки.
    with pytest.raises(ValueError, match="уже отменена"):
        db.refund_closed_games_atomic(day, 3, ("fri-17",), plan.refunds)
    assert plan_cancellation(day, 3) is None
    game = db.get_game("fri-17")
    assert game is not None and game["status"] == "cancelled"
    assert balances() == {1001: -150, 1002: 0, 1003: expected_balance, 1004: 0}
    assert db.get_fund_balance() == 2500
    assert db.get_game_skips() == [*skips, (day, 3)]
    with db._connect() as conn:
        refunds = conn.execute("""
            SELECT player_id, amount, refund_subscription_id FROM transactions
            WHERE refund_poll_id = 'fri-17' ORDER BY player_id
        """).fetchall()
    assert refunds == [(1001, 150, None), (1002, 150, None), (1003, share.amount, 11)]
