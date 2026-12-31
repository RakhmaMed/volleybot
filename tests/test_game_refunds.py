"""Возвраты по закрытым играм и подтверждение операции через Telegram."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update

from src import db
from src.db2 import DB
from src.db_schema import SCHEMA_VERSION, prepare_database
from src.handlers import register_handlers
from src.services import PollService
from src.services.game_cancellation import plan_cancellation
from src.services.poll_service import calculate_subscription

DAY = "2025-01-03"  # Пятница, всего в январе пять пятниц.


def _hall(test_db: DB, name="Академия", weekday="fri"):
    return db.save_poll_template(
        test_db,
        {
            "name": name,
            "message": "Игра?",
            "game_day": weekday,
            "game_hour_utc": 16,
            "cost": 200,
            "cost_per_game": 1500,
        }
    )


def _closed(test_db: DB, hall, poll="game", day=DAY, name="Академия"):
    assert db.create_game(
        test_db,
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
    assert db.close_game(test_db, poll, closed_at="2025-01-03T15:30:00+00:00")


def _participant(test_db: DB, uid, source, cost=0):
    db.ensure_player(test_db, uid)
    return {
        "player_id": uid,
        "roster_bucket": "main",
        "sort_order": uid,
        "is_subscriber": source == "subscription",
        "charged_amount": cost,
        "charge_source": source,
    }


def _apply(test_db: DB, plan):
    db.refund_closed_games_atomic(
        test_db,
        plan.game_date, plan.hall_id, tuple(pid for pid, _ in plan.games), plan.refunds
    )


def _balance(test_db: DB, uid):
    return db.get_player_balance(test_db, uid)["balance"]


async def test_confirm_historical_refunds_only_once(
    test_db: DB, admin_user, regular_user, admin_service
):
    hall = _hall(test_db)
    _closed(test_db, hall, day=None)
    other = _hall(test_db, "Другой зал")
    _closed(test_db, other, poll="other", name="Другой зал")
    db.save_game_participants(
        test_db,
        "game",
        [
            _participant(test_db, 1, "single_game", 150),
            _participant(test_db, 2, "subscription"),
            _participant(test_db, 3, "none"),
            _participant(test_db, 4, "subscription"),
        ],
    )
    db.update_player_balance(test_db, 1, 50)  # после игры баланс уже изменился
    db.update_player_and_transaction_atomic(
        test_db, 2, -500, "Абонемент: Академия (2025-01)"
    )
    db.ensure_player(test_db, 5)
    db.update_player_and_transaction_atomic(
        test_db, 5, -850, "Абонемент: Академия, Другой зал (2025-01)"
    )
    db.update_fund_balance(test_db, 3000)
    bot = AsyncMock(spec=Bot)
    dp = Dispatcher(
        admin_service=admin_service,
        scheduler=MagicMock(),
        bot_state_service=MagicMock(),
        poll_service=PollService(test_db),
    )
    register_handlers(dp, bot, test_db)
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
    assert db.get_game_skips(test_db) == []
    assert db.get_game(test_db, "game")["status"] == "closed"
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
        assert _balance(test_db, 1) == 50
        await confirm(admin_user)
        await confirm(admin_user)
        refresh.assert_called_once()
    assert [_balance(test_db, i) for i in range(1, 6)] == [200, -400, 0, 0, -765]
    assert db.get_game(test_db, "game")["status"] == "cancelled"
    assert db.get_game(test_db, "other")["status"] == "closed"
    assert db.get_game_skips(test_db) == [(DAY, hall)]
    assert db.get_fund_balance(test_db) == 3000
    summary = db.get_stats_summary(test_db)
    assert summary["topups_sum"] == 0
    assert summary["games_count"] == 1
    assert db.count_player_regular_participations(test_db, 1) == 0
    assert plan_cancellation(test_db, DAY, hall) is None
    assert (
        test_db.conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE refund_poll_id = 'game'"
        ).fetchone()[0]
        == 3
    )


def test_combo_reuses_original_calendar_and_rounds_cumulative_refunds(test_db: DB):
    """Отмена всех оплаченных пятниц возвращает ровно пятничную долю комбо."""
    hall = _hall(test_db)
    tuesday = _hall(test_db, "Вторник", "tue")
    result = calculate_subscription(
        db.get_poll_templates(test_db),
        {"Академия": {42}, "Вторник": {42}},
        "2025-01",
        game_skips=[(DAY, hall)],
    )
    PollService(test_db)._apply_subscription_charges(result, "2025-01")
    assert _balance(test_db, 42) == -850

    # В январе пять пятниц, но 3 января исключили ещё до покупки. Снимок
    # привязан к ID залов: после переименования нельзя пересчитать абонемент.
    charge_id, snapshot = test_db.conn.execute(
        "SELECT id, subscription_json FROM transactions WHERE player_id = 42 AND amount = -850"
    ).fetchone()
    assert json.loads(snapshot) == {
        str(hall): {"games": 4, "excluded": [DAY]},
        str(tuesday): {"games": 4, "excluded": []},
    }
    _closed(test_db, hall, poll="excluded")
    assert plan_cancellation(test_db, DAY, hall).refunds == ()

    # 425 ₽ нельзя разделить на четыре без остатка. Округляется накопленная
    # сумма возврата, а не цена отдельной игры. Вторник остаётся оплаченным.
    paid_fridays = (10, 17, 24, 31)
    for i, day in enumerate(paid_fridays):
        when = f"2025-01-{day}"
        _closed(test_db, hall, poll=str(day), day=when, name="Новое название")
        plan = plan_cancellation(test_db, when, hall)
        assert plan.legacy_count == 0
        assert plan.refunds[0].amount == [106, 107, 106, 106][i]
        _apply(test_db, plan)
    assert _balance(test_db, 42) == -425

    # Проверяем проводки, а не только итоговый баланс: следующий расчёт
    # ищет предыдущие возвраты по исходному списанию и ID зала.
    links = test_db.conn.execute(
        "SELECT refund_poll_id, refund_subscription_id, poll_template_id "
        "FROM transactions WHERE player_id = 42 AND amount > 0 ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in links] == [
        (str(day), charge_id, hall) for day in paid_fridays
    ]


@pytest.mark.parametrize(
    "step",
    [
        "UPDATE ON games WHEN NEW.poll_id = 'other'",
        "INSERT ON transactions WHEN NEW.player_id = 2",
        "UPDATE ON players WHEN NEW.id = 2",
        "INSERT ON game_skips",
    ],
)
def test_bulk_refund_rolls_back_everything_on_each_step(test_db: DB, step: str) -> None:
    first = _hall(test_db)
    second = _hall(test_db, "Другой зал")
    _closed(test_db, first)
    _closed(test_db, second, poll="other", name="Другой зал")
    db.save_game_participants(
        test_db, "game", [_participant(test_db, 1, "single_game", 100)]
    )
    db.save_game_participants(
        test_db, "other", [_participant(test_db, 2, "single_game", 150)]
    )
    plan = plan_cancellation(test_db, DAY, None)
    assert plan is not None
    # Сбой после изменения второй игры, проводки, баланса или записи
    # исключения не должен оставить даже частично применённый возврат.
    test_db.conn.execute(f"""
        CREATE TRIGGER fail_step AFTER {step}
        BEGIN SELECT RAISE(FAIL, 'сбой возврата'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="сбой возврата"):
        _apply(test_db, plan)
    for poll_id in ("game", "other"):
        game = db.get_game(test_db, poll_id)
        assert game is not None and game["status"] == "closed"
    assert db.get_game_skips(test_db) == []
    assert _balance(test_db, 1) == _balance(test_db, 2) == 0
    assert test_db.conn.execute("SELECT * FROM transactions").fetchall() == []
    test_db.conn.execute("DROP TRIGGER fail_step")
    _apply(test_db, plan)
    with pytest.raises(ValueError, match="уже отменена"):
        _apply(test_db, plan)
    assert _balance(test_db, 1) == 100
    assert _balance(test_db, 2) == 150


def test_overlapping_previews_must_be_recalculated(test_db: DB):
    hall = _hall(test_db)
    _closed(test_db, hall)
    _closed(test_db, hall, poll="second", day="2025-01-10")
    db.ensure_player(test_db, 12)
    db.update_player_and_transaction_atomic(
        test_db, 12, -500, "Абонемент: Академия (2025-01)"
    )
    first = plan_cancellation(test_db, DAY, hall)
    stale = plan_cancellation(test_db, "2025-01-10", hall)
    _apply(test_db, first)
    with pytest.raises(ValueError, match="предыдущих возвратов"):
        _apply(test_db, stale)
    assert db.get_game(test_db, "second")["status"] == "closed"
    assert _balance(test_db, 12) == -400
    _apply(test_db, plan_cancellation(test_db, "2025-01-10", hall))
    assert _balance(test_db, 12) == -300


def test_ambiguous_and_other_month_charges_do_not_generate_refunds(test_db: DB):
    _closed(test_db, _hall(test_db))
    db.save_game_participants(
        test_db,
        "game",
        [
            _participant(test_db, 1, "subscription"),
            _participant(test_db, 2, "subscription"),
        ],
    )
    for _ in range(2):
        db.add_transaction(test_db, 1, -450, "Абонемент: Академия (2025-01)")
    db.add_transaction(test_db, 2, -450, "Абонемент: Академия (2025-02)")
    plan = plan_cancellation(test_db, DAY, None)
    assert plan.manual_count == 2
    assert plan.refunds == ()


def test_upgrade_existing_transactions_preserves_old_charges(
    test_db: DB, temp_db: Path
):
    db.ensure_player(test_db, 1)
    db.add_transaction(test_db, 1, -500, "Абонемент: Академия (2025-01)")
    test_db.conn.execute("PRAGMA user_version = 9")
    test_db.conn.execute("PRAGMA application_id = 0")
    test_db.conn.execute("DROP TABLE game_skips")
    test_db.conn.execute("DROP INDEX idx_transactions_refund")
    for column in ("subscription_json", "refund_poll_id", "refund_subscription_id"):
        test_db.conn.execute(f"ALTER TABLE transactions DROP COLUMN {column}")
    # Старая проводка не содержит JSON: после переноса остаётся расчёт по описанию.
    prepared = temp_db.with_name("prepared.db")
    prepare_database(temp_db, prepared)
    with closing(DB(prepared)) as ready:
        assert ready.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        _closed(ready, _hall(ready))
        assert plan_cancellation(ready, DAY, None).refunds[0].amount == 100
