"""Отмена голосования за конкретную игру без списаний."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import StopPoll
from aiogram.types import Chat, Message, Update

from src import db
from src.handlers import register_handlers
from src.poll import VoterInfo
from src.scheduler import create_close_poll_job
from src.services import PollService

GAME_DAY = "2099-01-02"  # пятница
CHAT_ID = -1001234567890


def _game(poll_id, *, day=GAME_DAY, hour=16, weekday="fri"):
    hall_id = db.save_poll_template(
        {
            "name": poll_id,
            "message": "Игра?",
            "cost": 150,
            "game_day": weekday,
            "game_hour_utc": hour,
        }
    )
    assert db.create_game(
        poll_id=poll_id,
        kind="regular",
        status="open",
        poll_template_id=hall_id,
        poll_name_snapshot=poll_id,
        question_snapshot="Игра?",
        chat_id=CHAT_ID,
        poll_message_id=10 * hall_id,
        info_message_id=10 * hall_id + 1,
        opened_at="2099-01-01T09:00:00+00:00",
        game_date=day,
    )
    return hall_id


@pytest.fixture
def bot():
    mock = AsyncMock(spec=Bot)
    mock.send_message.return_value = MagicMock(message_id=1000)
    return mock


@pytest.fixture
def service():
    return PollService()


@pytest.fixture
def command(bot, service, admin_user, admin_service):
    dp = Dispatcher(
        admin_service=admin_service,
        scheduler=MagicMock(),
        bot_state_service=MagicMock(),
        poll_service=service,
    )
    register_handlers(dp, bot)

    async def run(text):
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=admin_user,
            text=text,
            chat=Chat(id=CHAT_ID, type="supergroup"),
        )
        with patch("src.handlers.refresh_scheduler"):
            await dp.feed_update(bot, Update(update_id=1, message=message))
        return bot.call_args.args[0].text

    return run


async def test_skip_active_poll_before_closing(bot, service, command):
    hall_id = _game("Академия", day=None)
    _game("Другой зал")
    assert db.create_game(
        poll_id="monthly",
        kind="monthly_subscription",
        status="open",
        poll_template_id=None,
        poll_name_snapshot="monthly_subscription",
        question_snapshot="Абонемент?",
        chat_id=CHAT_ID,
        poll_message_id=33,
        opened_at="2099-01-01T09:00:00+00:00",
        target_month_snapshot="2099-01",
    )
    db.ensure_player(42)
    db.save_monthly_vote("monthly", 42, [0])
    service.load_persisted_state()
    data = service.get_poll_data("Академия")
    assert data.game_date == GAME_DAY
    data.yes_voters.append(VoterInfo(id=42, name="Игрок"))
    service.create_update_task("Академия", bot)
    update = service._update_tasks["Академия"]
    service.persist_state()

    reply = await command(f"/cancel_game {GAME_DAY} {hall_id}")
    assert "Отменено игр без списания: 1" in reply
    with pytest.raises(asyncio.CancelledError):
        await update
    assert db.get_game("Академия")["status"] == "cancelled"
    assert not service.has_poll("Академия")
    assert db.get_game("Другой зал")["status"] == "open"
    assert db.get_open_monthly_game()["poll_id"] == "monthly"
    assert service.get_poll_data("monthly").monthly_votes == {42: [0]}
    assert "Академия" not in db.load_state(db.POLL_STATE_KEY)
    bot.stop_poll.assert_awaited_once_with(chat_id=CHAT_ID, message_id=10 * hall_id)
    bot.delete_message.assert_awaited_once_with(
        chat_id=CHAT_ID, message_id=10 * hall_id + 1
    )
    notification = bot.send_message.await_args.kwargs
    assert notification["chat_id"] == CHAT_ID
    assert "Игра отменена" in notification["text"]
    assert "02.01.2099 в 19:00 МСК" in notification["text"]
    assert "не списаны" in notification["text"]

    await command(f"/cancel_game {GAME_DAY} {hall_id}")
    await command(f"/unskip {GAME_DAY} {hall_id}")
    service.load_persisted_state()
    await create_close_poll_job(bot, service, poll_template_id=hall_id)()
    assert db.get_game("Академия")["status"] == "cancelled"
    assert db.get_player_balance(42)["balance"] == 0
    assert db.count_player_regular_participations(42) == 0
    assert db.get_stats_summary()["games_count"] == 0
    bot.send_message.assert_awaited_once()


async def test_global_skip_matches_moscow_date_not_opening_day(bot, service, command):
    _game("Ночная", day=None, hour=22, weekday="thu")
    _game("Вечерняя")
    _game("Следующая неделя", day="2099-01-09")
    service.load_persisted_state()
    await command(f"/cancel_game {GAME_DAY}")
    assert db.get_game("Ночная")["status"] == "cancelled"
    assert db.get_game("Вечерняя")["status"] == "cancelled"
    assert db.get_game("Следующая неделя")["status"] == "open"
    assert bot.stop_poll.await_count == 2
    assert any(
        "02.01.2099 в 01:00" in call.kwargs["text"]
        for call in bot.send_message.await_args_list
    )


async def test_skip_after_close_warns_without_refund(bot, service, command):
    _game("Академия", day=None)
    db.ensure_player(42)
    service.load_persisted_state()
    service.get_poll_data("Академия").yes_voters.append(VoterInfo(id=42, name="Игрок"))
    await service.close_poll(bot, "Академия")
    assert db.get_player_balance(42)["balance"] == -150
    bot.reset_mock()
    reply = await command(f"/cancel_game {GAME_DAY}")
    assert "Академия" in reply and "возврата нет" in reply
    assert db.get_game("Академия")["status"] == "closed"
    assert db.get_player_balance(42)["balance"] == -150
    assert db.count_player_regular_participations(42) == 1
    bot.stop_poll.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_telegram_failure_cannot_reactivate_cancelled_game(bot, service, command):
    _game("Академия")
    service.load_persisted_state()
    bot.stop_poll.side_effect = TelegramBadRequest(
        method=StopPoll(chat_id=CHAT_ID, message_id=10), message="not enough rights"
    )
    reply = await command(f"/cancel_game {GAME_DAY}")
    assert "проверьте остановку" in reply
    assert db.get_game("Академия")["status"] == "cancelled"
    bot.delete_message.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    assert "Голоса больше не учитываются" in bot.send_message.await_args.kwargs["text"]
    assert not db.close_game("Академия", closed_at="2099-01-02T15:30:00+00:00")


async def test_scheduled_close_honours_saved_skip_after_restart(bot, service):
    hall_id = _game("Академия", day=None)
    db.add_game_skip(GAME_DAY, hall_id)
    service.load_persisted_state()
    with patch.object(service, "_process_payment_deduction") as charge:
        await create_close_poll_job(bot, service, poll_template_id=hall_id)()
    charge.assert_not_awaited()
    assert db.get_game("Академия")["status"] == "cancelled"


async def test_skip_while_poll_is_being_published(bot, service, command):
    hall_id = db.save_poll_template(
        {
            "name": "Академия",
            "message": "Игра?",
            "game_day": "fri",
            "game_hour_utc": 16,
        }
    )

    async def send_poll(**kwargs):
        await command(f"/cancel_game {GAME_DAY}")
        return MagicMock(message_id=12, poll=MagicMock(id="publishing"))

    bot.send_poll.side_effect = send_poll
    with patch("src.services.poll_service.datetime") as clock:
        clock.now.return_value = datetime(2099, 1, 1, 9, tzinfo=UTC)
        await service.open_regular_poll(bot, CHAT_ID, hall_id, True)
    game = db.get_game("publishing")
    assert game["game_date"] == GAME_DAY
    assert game["status"] == "cancelled"
    assert not service.has_poll("publishing")
    bot.stop_poll.assert_awaited_once_with(chat_id=CHAT_ID, message_id=12)


async def test_skip_during_telegram_stop_prevents_charge(bot, service, command):
    _game("Академия")
    service.load_persisted_state()

    async def stop(**kwargs):
        bot.stop_poll.side_effect = None
        await command(f"/cancel_game {GAME_DAY}")
        return True

    bot.stop_poll.side_effect = stop
    with patch.object(service, "_process_payment_deduction") as charge:
        await service.close_poll(bot, "Академия")
    charge.assert_not_awaited()
    assert db.get_game("Академия")["status"] == "cancelled"
    bot.send_message.assert_awaited_once()
