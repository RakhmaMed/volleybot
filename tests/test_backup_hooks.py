"""Вызовы резервного копирования из обработчиков и сервиса опросов."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, Update
from returns.result import Success

from src.db2 import DB, create_game
from src.poll import PollData
from src.services import BotStateService, PollService
lazy from src.handlers import register_handlers


@pytest.mark.asyncio
class TestBackupHooks:
    async def test_start_command_creates_backup_before_enabling(
        self, admin_user, admin_service, test_db: DB
    ):
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        bot_state_service.set_enabled(False)
        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": bot_state_service,
                "poll_service": PollService(test_db),
            }
        )
        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=1,
            date=datetime.now(),
            chat=chat,
            from_user=admin_user,
            text="/start",
        )

        with patch("src.handlers.create_backup") as create_backup_mock:
            create_backup_mock.return_value = Success(
                test_db.path.with_name("start.sqlite3")
            )
            await dp.feed_update(bot, Update(update_id=1, message=message))

        create_backup_mock.assert_called_once_with(test_db, "bot_start_command")
        assert bot_state_service.is_enabled() is True

    async def test_stop_command_creates_backup_before_disabling(
        self, admin_user, admin_service, test_db: DB
    ):
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        bot_state_service.set_enabled(True)
        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": bot_state_service,
                "poll_service": PollService(test_db),
            }
        )
        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=1,
            date=datetime.now(),
            chat=chat,
            from_user=admin_user,
            text="/stop",
        )

        with patch("src.handlers.create_backup") as create_backup_mock:
            create_backup_mock.return_value = Success(
                test_db.path.with_name("stop.sqlite3")
            )
            await dp.feed_update(bot, Update(update_id=1, message=message))

        create_backup_mock.assert_called_once_with(test_db, "bot_stop_command")
        assert bot_state_service.is_enabled() is False

    async def test_close_poll_creates_daily_backup(self, test_db: DB):
        bot = AsyncMock(spec=Bot)
        bot.stop_poll = AsyncMock()
        bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=10))
        bot.delete_message = AsyncMock()

        poll_service = PollService(test_db)
        create_game(
            test_db,
            poll_id="daily-1",
            kind="regular",
            status="open",
            poll_template_id=None,
            poll_name_snapshot="Пятница",
            question_snapshot="Игра?",
            chat_id=-1001234567890,
            poll_message_id=1,
            info_message_id=2,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()
        poll_service.load_persisted_state()

        with patch("src.db2.create_backup") as create_backup_mock:
            create_backup_mock.return_value = Success(
                test_db.path.with_name("daily.sqlite3")
            )
            assert await poll_service.close_poll(bot, "daily-1") is True

        create_backup_mock.assert_called_once_with(test_db, "daily_poll_finalize")

    async def test_close_poll_creates_monthly_backup(self, test_db: DB):
        create_game(
            test_db,
            poll_id="monthly-1",
            kind="monthly_subscription",
            status="open",
            poll_template_id=None,
            poll_name_snapshot="monthly_subscription",
            question_snapshot="Абонемент?",
            chat_id=-1001234567890,
            poll_message_id=1,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()

        bot = AsyncMock(spec=Bot)
        bot.stop_poll = AsyncMock()
        bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=10))

        poll_service = PollService(test_db)
        poll_service._poll_data["monthly-1"] = PollData(
            kind="monthly_subscription",
            poll_name_snapshot="monthly_subscription",
            chat_id=-1001234567890,
            poll_msg_id=1,
            options=["Hall A", "смотреть результат"],
            option_poll_names=["Hall A", None],
            monthly_votes={},
        )

        with patch("src.db2.create_backup") as create_backup_mock:
            create_backup_mock.return_value = Success(
                test_db.path.with_name("monthly.sqlite3")
            )
            await poll_service.close_poll(bot, "monthly-1")

        create_backup_mock.assert_called_once_with(test_db, "monthly_poll_finalize")
