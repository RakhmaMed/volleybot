"""Возвраты по закрытым играм и подтверждение операции через Telegram."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update

from src import db
from src.db_schema import SCHEMA_VERSION, prepare_database
from src.handlers import register_handlers
from src.services import PollService
from src.services.game_cancellation import plan_cancellation
from src.services.poll_service import calculate_subscription

DAY = "2025-01-03"  # Пятница, всего в январе пять пятниц.


def _hall(name="Академия", weekday="fri"):
    return db.save_poll_template(
        {
            "name": name,
            "message": "Игра?",
            "game_day": weekday,
            "game_hour_utc": 16,
            "cost": 200,
            "cost_per_game": 1500,
        }
    )


def _closed(hall, poll="game", day=DAY, name="Академия"):
    assert db.create_game(
        poll_id=poll,
        kind="regular",
        status="open",
        poll_template_id=hall,
        poll_name_snapshot=name,
        question_snapshot="Игра?",
        chat_id=-1001234567890,
        poll_message_id=42,
        opened_at="2025-01-02T09:00:00+00:00",
        game_date=day,
    )
    assert db.close_game(poll, closed_at="2025-01-03T15:30:00+00:00")


def _participant(uid, source, cost=0):
    db.ensure_player(uid)
    return {
        "player_id": uid,
        "roster_bucket": "main",
        "sort_order": uid,
        "is_subscriber": source == "subscription",
        "charged_amount": cost,
        "charge_source": source,
    }


def _apply(plan):
    db.refund_closed_games_atomic(
        plan.game_date, plan.hall_id, tuple(pid for pid, _ in plan.games), plan.refunds
    )


def _balance(uid):
    return db.get_player_balance(uid)["balance"]


async def test_confirm_historical_refunds_only_once(
    admin_user, regular_user, admin_service
):
    hall = _hall()
    _closed(hall, day=None)
    other = _hall("Другой зал")
    _closed(other, poll="other", name="Другой зал")
    db.save_game_participants(
        "game",
        [
            _participant(1, "single_game", 150),
            _participant(2, "subscription"),
            _participant(3, "none"),
            _participant(4, "subscription"),
        ],
    )
    db.update_player_balance(1, 50)  # после игры баланс уже изменился
    db.update_player_and_transaction_atomic(2, -500, "Абонемент: Академия (2025-01)")
    db.ensure_player(5)
    db.update_player_and_transaction_atomic(
        5, -850, "Абонемент: Академия, Другой зал (2025-01)"
    )
    db.update_fund_balance(3000)
    bot = AsyncMock(spec=Bot)
    dp = Dispatcher(
        admin_service=admin_service,
        scheduler=MagicMock(),
        bot_state_service=MagicMock(),
        poll_service=PollService(),
    )
    register_handlers(dp, bot)
    chat = Chat(id=-1001234567890, type="supergroup")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=chat,
        from_user=admin_user,
        text=f"/cancel_game {DAY} {hall}",
    )
    await dp.feed_update(bot, Update(update_id=1, message=message))
    preview = bot.call_args.args[0]
    assert "335 ₽" in preview.text
    assert "Проверьте вручную" in preview.text
    assert db.get_game_skips() == []
    assert db.get_game("game")["status"] == "closed"
    data = preview.reply_markup.inline_keyboard[0][0].callback_data
    assert len(data.encode()) <= 64

    async def confirm(user):
        cb = CallbackQuery(
            id="test",
            from_user=user,
            chat_instance="chat",
            data=data,
            message=Message(message_id=2, date=datetime.now(UTC), chat=chat),
        )
        await dp.feed_update(bot, Update(update_id=2, callback_query=cb))

    with patch("src.handlers.refresh_scheduler") as refresh:
        await confirm(regular_user)
        assert _balance(1) == 50
        await confirm(admin_user)
        await confirm(admin_user)
        refresh.assert_called_once()
    assert [_balance(i) for i in range(1, 6)] == [200, -400, 0, 0, -765]
    assert db.get_game("game")["status"] == "cancelled"
    assert db.get_game("other")["status"] == "closed"
    assert db.get_game_skips() == [(DAY, hall)]
    assert db.get_fund_balance() == 3000
    summary = db.get_stats_summary()
    assert summary["topups_sum"] == 0
    assert summary["games_count"] == 1
    assert db.count_player_regular_participations(1) == 0
    assert plan_cancellation(DAY, hall) is None
    with db._connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE refund_poll_id = 'game'"
            ).fetchone()[0]
            == 3
        )


def test_combo_reuses_original_calendar_and_rounds_cumulative_refunds():
    """Отмена всех оплаченных пятниц возвращает ровно пятничную долю комбо."""
    hall = _hall()
    tuesday = _hall("Вторник", "tue")
    result = calculate_subscription(
        db.get_poll_templates(),
        {"Академия": {42}, "Вторник": {42}},
        "2025-01",
        game_skips=[(DAY, hall)],
    )
    PollService._apply_subscription_charges(result, "2025-01")
    assert _balance(42) == -850

    # В январе пять пятниц, но 3 января исключили ещё до покупки. Снимок
    # привязан к ID залов: после переименования нельзя пересчитать абонемент.
    with db._connect() as conn:
        charge_id, snapshot = conn.execute(
            "SELECT id, subscription_json FROM transactions WHERE player_id = 42 AND amount = -850"
        ).fetchone()
    assert json.loads(snapshot) == {
        str(hall): {"games": 4, "excluded": [DAY]},
        str(tuesday): {"games": 4, "excluded": []},
    }
    _closed(hall, poll="excluded")
    assert plan_cancellation(DAY, hall).refunds == ()

    # 425 ₽ нельзя разделить на четыре без остатка. Округляется накопленная
    # сумма возврата, а не цена отдельной игры. Вторник остаётся оплаченным.
    paid_fridays = (10, 17, 24, 31)
    for i, day in enumerate(paid_fridays):
        when = f"2025-01-{day}"
        _closed(hall, poll=str(day), day=when, name="Новое название")
        plan = plan_cancellation(when, hall)
        assert plan.legacy_count == 0
        assert plan.refunds[0].amount == [106, 107, 106, 106][i]
        _apply(plan)
    assert _balance(42) == -425

    # Проверяем проводки, а не только итоговый баланс: следующий расчёт
    # ищет предыдущие возвраты по исходному списанию и ID зала.
    with db._connect() as conn:
        links = conn.execute(
            "SELECT refund_poll_id, refund_subscription_id, poll_template_id "
            "FROM transactions WHERE player_id = 42 AND amount > 0 ORDER BY id"
        ).fetchall()
    assert links == [(str(day), charge_id, hall) for day in paid_fridays]


@pytest.mark.parametrize(
    "step",
    [
        "UPDATE ON games WHEN NEW.poll_id = 'other'",
        "INSERT ON transactions WHEN NEW.player_id = 2",
        "UPDATE ON players WHEN NEW.id = 2",
        "INSERT ON game_skips",
    ],
)
def test_bulk_refund_rolls_back_everything_on_each_step(step: str) -> None:
    first = _hall()
    second = _hall("Другой зал")
    _closed(first)
    _closed(second, poll="other", name="Другой зал")
    db.save_game_participants("game", [_participant(1, "single_game", 100)])
    db.save_game_participants("other", [_participant(2, "single_game", 150)])
    plan = plan_cancellation(DAY, None)
    assert plan is not None
    with db._connect() as conn:
        # Сбой после изменения второй игры, проводки, баланса или записи
        # исключения не должен оставить даже частично применённый возврат.
        conn.execute(f"""
            CREATE TRIGGER fail_step AFTER {step}
            BEGIN SELECT RAISE(FAIL, 'сбой возврата'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="сбой возврата"):
        _apply(plan)
    for poll_id in ("game", "other"):
        game = db.get_game(poll_id)
        assert game is not None and game["status"] == "closed"
    assert db.get_game_skips() == []
    assert _balance(1) == _balance(2) == 0
    with db._connect() as conn:
        assert conn.execute("SELECT * FROM transactions").fetchall() == []
        conn.execute("DROP TRIGGER fail_step")
    _apply(plan)
    with pytest.raises(ValueError, match="уже отменена"):
        _apply(plan)
    assert _balance(1) == 100
    assert _balance(2) == 150


def test_overlapping_previews_must_be_recalculated():
    hall = _hall()
    _closed(hall)
    _closed(hall, poll="second", day="2025-01-10")
    db.ensure_player(12)
    db.update_player_and_transaction_atomic(12, -500, "Абонемент: Академия (2025-01)")
    first = plan_cancellation(DAY, hall)
    stale = plan_cancellation("2025-01-10", hall)
    _apply(first)
    with pytest.raises(ValueError, match="предыдущих возвратов"):
        _apply(stale)
    assert db.get_game("second")["status"] == "closed"
    assert _balance(12) == -400
    _apply(plan_cancellation("2025-01-10", hall))
    assert _balance(12) == -300


def test_ambiguous_and_other_month_charges_do_not_generate_refunds():
    _closed(_hall())
    db.save_game_participants(
        "game",
        [
            _participant(1, "subscription"),
            _participant(2, "subscription"),
        ],
    )
    for _ in range(2):
        db.add_transaction(1, -450, "Абонемент: Академия (2025-01)")
    db.add_transaction(2, -450, "Абонемент: Академия (2025-02)")
    plan = plan_cancellation(DAY, None)
    assert plan.manual_count == 2
    assert plan.refunds == ()


def test_upgrade_existing_transactions_preserves_old_charges(
    temp_db: Path, monkeypatch: pytest.MonkeyPatch
):
    db.init_db()
    db.ensure_player(1)
    db.add_transaction(1, -500, "Абонемент: Академия (2025-01)")
    with db._connect() as conn:
        conn.execute("PRAGMA user_version = 9")
        conn.execute("PRAGMA application_id = 0")
        conn.execute("DROP TABLE game_skips")
        conn.execute("DROP INDEX idx_transactions_refund")
        for column in ("subscription_json", "refund_poll_id", "refund_subscription_id"):
            conn.execute(f"ALTER TABLE transactions DROP COLUMN {column}")
    # Старая проводка не содержит JSON: после переноса остаётся расчёт по описанию.
    prepared = temp_db.with_name("prepared.db")
    prepare_database(temp_db, prepared)
    monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(prepared))
    with db._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    _closed(_hall())
    assert plan_cancellation(DAY, None).refunds[0].amount == 100
