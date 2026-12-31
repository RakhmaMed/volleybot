import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, Update
from aiohttp import web

from src import bot as app
from src import db2
from src.bot import on_shutdown, on_startup
from src.config import CHAT_ID
from src.handlers import register_handlers
from src.services import BotStateService, PollService

type LifecycleHook = Callable[[], Awaitable[None]]


@pytest.mark.parametrize("mode", ["polling", "webhook"])
async def test_missing_volume_stops_startup_before_telegram(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Если том не смонтирован, нельзя создавать даже родительский каталог:
    # в нём бот мог бы начать вести вторую, пустую историю платежей.
    missing = tmp_path / "missing-volume" / "volleybot.db"
    monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(missing))
    with (
        patch("src.bot.Bot") as telegram,
        pytest.raises(sqlite3.OperationalError, match="missing-volume"),
    ):
        if mode == "polling":
            await app.run_polling()
        else:
            app.run_webhook()
    telegram.assert_not_called()
    assert not missing.parent.exists()


@pytest.mark.asyncio
async def test_on_startup_only_notifies_admin_about_startup(test_db: db2.DB):
    # Даже если тариф испортили уже после деплоя, перезапуск не должен повторять
    # диагностику валидатора в личных сообщениях администратора.
    db2.save_poll_template(
        test_db, {"name": "Среда", "message": "Игра", "cost": 150, "cost_per_game": 0}
    ).unwrap()
    bot = AsyncMock()
    scheduler = MagicMock()
    scheduler.start = MagicMock()
    bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
    poll_service = PollService(test_db)

    with (
        patch("src.bot.cleanup_old_backups"),
        patch("src.bot.create_backup"),
        patch("src.bot.setup_bot_commands", new=AsyncMock()),
        patch("src.bot.setup_scheduler"),
        patch("src.bot.ADMIN_USER_ID", 777),

    ):
        await on_startup(bot, scheduler, bot_state_service, poll_service, test_db)

    bot.send_message.assert_awaited_once_with(chat_id=777, text="🟢 Бот запущен (polling).")


@pytest.mark.asyncio
async def test_on_shutdown_notifies_admin_about_stop(test_db: db2.DB):
    bot = AsyncMock()
    bot.session = SimpleNamespace(close=AsyncMock())
    scheduler = MagicMock()
    scheduler.running = True
    scheduler.shutdown = MagicMock()
    bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
    poll_service = PollService(test_db)

    with (
        patch("src.bot.create_backup"),
        patch("src.bot.ADMIN_USER_ID", 777),
    ):
        await on_shutdown(bot, scheduler, bot_state_service, poll_service, test_db)

    bot.send_message.assert_awaited_once_with(chat_id=777, text="🔴 Бот остановлен.")
    scheduler.shutdown.assert_called_once()
    bot.session.close.assert_awaited_once()


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    bot = AsyncMock(spec=Bot)
    bot.id = 123
    bot.session = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(app, "Bot", MagicMock(return_value=bot))
    monkeypatch.setattr(app, "WEBHOOK_PATH", "/test")
    monkeypatch.setattr(app, "ADMIN_USER_ID", 777)
    return bot


@pytest.mark.parametrize("mode", ["polling", "webhook"])
def test_one_connection_from_startup_through_final_save(
    mode: str, temp_db: Path, telegram: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Не запускаем сервер и не получаем updates из сети. Сами сигналы запуска
    # и остановки оставляем настоящими, включая привязку webhook к aiohttp.
    register = MagicMock(wraps=register_handlers)
    monkeypatch.setattr(app, "register_handlers", register)
    other = temp_db.with_name("other.db")

    async def exercise(startup: LifecycleHook, shutdown: LifecycleHook) -> None:
        dp, bot, db = register.call_args.args
        # После создания сервисов меняем окружение. Если хоть один адаптер
        # снова прочитает путь, он потеряет зал или запишет состояние не туда.
        monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(other))
        db2.save_poll_template(
            db, {"name": "Зал", "message": "Игра", "place": "Школа"}
        ).unwrap()

        def check_network_boundary(*args: object, **kwargs: object) -> None:
            assert not db.conn.in_transaction

        telegram.side_effect = check_network_boundary
        telegram.send_message.side_effect = check_network_boundary
        telegram.set_my_commands.side_effect = check_network_boundary
        await startup()
        scheduler = dp.workflow_data["scheduler"]
        assert scheduler.running and scheduler.get_job("poll_open_1") is not None
        await dp.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(UTC),
                    chat=Chat(id=1, type="private"),
                    text="/schedule",
                ),
            ),
        )
        assert "Школа" in telegram.call_args.args[0].text

        # Отложенное обновление не должно проснуться после закрытия БД.
        service = dp.workflow_data["poll_service"]
        service.create_update_task("pending", bot)
        pending = service._update_tasks["pending"]
        await shutdown()
        assert not scheduler.running and pending.cancelled()
        assert db2.load_state(db, "poll_state").unwrap() == {}
        assert db2.load_state(db, "bot_state").unwrap() == {
            "bot_enabled": True,
            "chat_id": CHAT_ID,
        }
        assert not db.conn.in_transaction

    async def polling(dp: Dispatcher, bot: Bot) -> None:
        await exercise(dp.emit_startup, dp.emit_shutdown)

    def webhook(server: web.Application, **kwargs: object) -> None:
        server.freeze()
        asyncio.run(exercise(server.startup, server.shutdown))

    monkeypatch.setattr(Dispatcher, "start_polling", polling)
    monkeypatch.setattr(web, "run_app", webhook)
    with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
        if mode == "polling":
            asyncio.run(app.run_polling())
        else:
            app.run_webhook()

    # Копии имеют собственные файлы назначения. Исходник нельзя открывать
    # повторно даже в режиме чтения при создании этих копий.
    paths = [str(call.args[0]) for call in connect.call_args_list]
    assert [p for p in paths if not p.endswith(".sqlite3")] == [
        temp_db.as_uri() + "?mode=rw"
    ]
    assert not other.exists()
    db = register.call_args.args[2]
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.conn.execute("SELECT 1")


@pytest.mark.parametrize("mode", ["polling", "webhook"])
def test_service_constructor_failure_closes_db_before_dispatcher_exists(
    mode: str, telegram: AsyncMock
) -> None:
    # На этом этапе ещё нет даже shutdown-обработчика. Закрыть ресурс должен
    # владелец соединения, не пытаясь сохранить незагруженное состояние.
    with (
        patch(
            "src.bot.BotStateService", side_effect=RuntimeError("сбой сервиса")
        ) as init,
        pytest.raises(RuntimeError, match="сбой сервиса"),
    ):
        if mode == "polling":
            asyncio.run(app.run_polling())
        else:
            app.run_webhook()
    assert not telegram.mock_calls
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        init.call_args.args[0].conn.execute("SELECT 1")


@pytest.mark.parametrize("stage", ["startup", "shutdown"])
async def test_failed_lifecycle_stops_scheduler_and_closes_db(
    stage: str, telegram: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Отмена во время последнего сетевого вызова startup происходит уже после
    # старта планировщика. При сбое сохранения на выходе он тоже не должен жить.
    async def polling(dp: Dispatcher, bot: Bot) -> None:
        await dp.emit_startup()
        await dp.emit_shutdown()

    monkeypatch.setattr(Dispatcher, "start_polling", polling)
    if stage == "startup":
        telegram.send_message.side_effect = asyncio.CancelledError()
        expected = asyncio.CancelledError
    else:
        monkeypatch.setattr(PollService, "persist_state", MagicMock(side_effect=OSError))
        expected = OSError
    with (
        patch("src.bot.register_handlers", wraps=register_handlers) as register,
        pytest.raises(expected),
    ):
        await app.run_polling()
    dp, _, db = register.call_args.args
    assert not dp.workflow_data["scheduler"].running
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.conn.execute("SELECT 1")
