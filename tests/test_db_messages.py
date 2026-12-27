"""Бот не собирает переписку и не удаляет историю из старых файлов."""

import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.types import Chat, Message, Update, User
from returns.result import Success

from src import db, db2
from src.handlers import register_handlers, setup_bot_commands

LEGACY_MESSAGE = (1, -1001, 42, "Старая тестовая запись", 1719999999)


@pytest.fixture
def legacy_db(test_db: db2.DB) -> sqlite3.Connection:
    """Воспроизводим старую схему версии 9 только на синтетических данных."""
    assert db2.insert_player(test_db, 42) == Success(None)
    payment = db2.update_player_and_fund_balance_atomic(test_db, 42, 150, "Оплата")
    assert payment == Success(None)

    # Оставляем таблицу доступной для записи: иначе тест маршрутизации мог бы
    # пройти лишь потому, что старому обработчику некуда сохранять сообщения.
    test_db.conn.executescript("""
        CREATE TABLE messages (
            message_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            date INTEGER NOT NULL DEFAULT (unixepoch()),
            PRIMARY KEY (message_id, chat_id)
        );
        CREATE INDEX idx_messages_chat_created_at ON messages(chat_id, date DESC);
    """)
    test_db.conn.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?)", LEGACY_MESSAGE)
    return test_db.conn


def assert_history_unchanged(conn: sqlite3.Connection) -> None:
    # Проверяем и данные, и старый индекс: удалять их при запуске бот не должен.
    rows = conn.execute("SELECT * FROM messages")
    assert [tuple(row) for row in rows] == [LEGACY_MESSAGE]
    indexes = conn.execute("PRAGMA index_list(messages)")
    assert "idx_messages_chat_created_at" in {row[1] for row in indexes}


def test_new_game_database_has_no_message_history() -> None:
    db.init_db()
    db.ensure_player(42)
    assert db.update_player_and_fund_balance_atomic(42, 150, "Оплата")

    # Повторное открытие базы без истории не должно требовать её создания.
    db.init_db()
    player = db.get_player_balance(42)
    assert player is not None and player["balance"] == 150
    assert db.get_fund_balance() == 150
    with db._connect() as conn:
        assert conn.execute("PRAGMA table_info(messages)").fetchall() == []


def test_new_db2_database_has_no_message_history(test_db: db2.DB) -> None:
    assert test_db.conn.execute("PRAGMA table_info(messages)").fetchall() == []


def test_db2_reopens_legacy_database(
    temp_db: Path, legacy_db: sqlite3.Connection
) -> None:
    with closing(db2.DB(str(temp_db))) as reopened:
        assert db2.get_player_balance(reopened, 42) == Success(150)
        assert db2.get_fund_balance(reopened) == Success(150)
    assert_history_unchanged(legacy_db)


def test_game_database_preserves_legacy_history(legacy_db: sqlite3.Connection) -> None:
    # Рабочий API обновляет игровые таблицы с версии 9 до 10, а чужие данные
    # должны пережить и обновление, и следующий обычный запуск.
    db.init_db()
    db.init_db()
    player = db.get_player_balance(42)
    assert player is not None and player["balance"] == 150
    assert db.get_fund_balance() == 150
    assert_history_unchanged(legacy_db)


@pytest.mark.parametrize(
    "text", ["Приду на тренировку", "/ask Когда игра?", "/summary 5", "/get_msg"]
)
async def test_bot_ignores_chat_and_removed_commands(
    text: str,
    regular_user: User,
    legacy_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db.init_db()
    bot = AsyncMock(spec=Bot)
    dp = Dispatcher()
    register_handlers(dp, bot)
    message = Message(
        message_id=2,
        date=datetime.now(UTC),
        chat=Chat(id=-1001, type="supergroup"),
        from_user=regular_user,
        text=text,
    )

    # Вне мастера настройки зала такие сообщения не должны перехватываться
    # даже молчаливым обработчиком, который пишет текст в лог или SQLite.
    with caplog.at_level(logging.DEBUG):
        result = await dp.feed_update(bot, Update(update_id=1, message=message))

    assert result is UNHANDLED
    bot.assert_not_awaited()
    assert text not in caplog.text
    assert_history_unchanged(legacy_db)


async def test_removed_commands_are_absent_from_all_menus() -> None:
    bot = AsyncMock(spec=Bot)
    await setup_bot_commands(bot)

    # Личные чаты, группы и администраторы получают отдельные меню.
    menus = bot.set_my_commands.await_args_list
    assert len(menus) == 3
    for menu in menus:
        names = {command.command for command in menu.kwargs["commands"]}
        assert {"help", "schedule", "balance", "stats"} <= names
        assert names.isdisjoint({"ask", "summary", "get_msg"})
