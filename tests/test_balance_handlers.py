"""Тесты для команд управления балансом."""

from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    PollAnswer,
    Update,
)

from src.db2 import DB
from src.handlers import register_handlers
from src.services import BotStateService, PollService
from tests.poll_templates import make_poll_template


@pytest.mark.asyncio
class TestBalanceCommand:
    """Тесты для команды /balance."""

    @patch("src.handlers.get_fund_balance", return_value=0)
    @patch("src.handlers.get_players_with_balance")
    async def test_balance_as_admin(
        self,
        mock_get_players,
        mock_get_fund,
        admin_user,
        admin_service,
        test_db: DB,
    ):
        """Тест команды /balance от администратора."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_players.return_value = [
            {"id": 1, "name": "user1", "fullname": "User One", "balance": -500},
            {"id": 2, "name": "user2", "fullname": "User Two", "balance": 100},
            {"id": 3, "name": "user3", "fullname": "User Three", "balance": 200},
            {"id": 4, "name": "user4", "fullname": "User Four", "balance": -300},
        ]

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(spec=BotStateService),
                "poll_service": MagicMock(spec=PollService),
                "scheduler": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=1,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/balance",
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Положительный баланс" in method.text
        assert "Отрицательный баланс" in method.text
        # Положительный баланс остаётся в прежнем формате с ссылкой
        assert '<a href="https://t.me/user2">User Two</a>: <b>100 ₽</b>' in method.text
        # Для отрицательного баланса отображаются и имя, и @username
        assert "User One (@user1): <b>-500 ₽</b>" in method.text
        assert "Итого: 300 ₽" in method.text
        assert "Итого: -800 ₽" in method.text
        assert "Реквизиты для перевода" in method.text

    @patch("src.handlers.get_player_balance")
    async def test_balance_as_regular_user_zero(
        self, mock_get_balance, regular_user, admin_service, test_db: DB
    ):
        """Пользователь с нулевым балансом видит специальный текст."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_balance.return_value = {
            "id": regular_user.id,
            "name": regular_user.username,
            "fullname": regular_user.full_name,
            "balance": 0,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(spec=BotStateService),
                "poll_service": MagicMock(spec=PollService),
                "scheduler": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=2,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="/balance",
        )

        await dp.feed_update(bot, Update(update_id=2, message=message))

        mock_get_balance.assert_called_once_with(test_db, regular_user.id)
        assert bot.called
        method = bot.call_args.args[0]
        assert method.text == (
            "Чётко-чётко. Долгов нет 🤝\n\n"
            "ℹ️ Реквизиты для перевода — в описании группы."
        )


@pytest.mark.asyncio
class TestPayCommand:
    """Тесты для команды /pay."""

    @patch("src.handlers.update_player_and_fund_balance_atomic", return_value=True)
    @patch("src.handlers.get_player_balance")
    @patch("src.handlers.ensure_player")
    async def test_pay_reply_as_admin(
        self,
        mock_ensure,
        mock_get_balance,
        mock_update,
        admin_user,
        regular_user,
        admin_service,
        test_db: DB,
    ):
        """Тест команды /pay в ответ на сообщение."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_update.return_value = True
        mock_get_balance.return_value = {"balance": 500}

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        reply_message = Message(
            message_id=1,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="hello",
        )

        message = Message(
            message_id=2,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/pay 500",
            reply_to_message=reply_message,
        )

        await dp.feed_update(bot, Update(update_id=2, message=message))

        mock_ensure.assert_called_with(
            test_db,
            user_id=regular_user.id,
            name=regular_user.username,
            fullname=regular_user.full_name,
        )
        mock_update.assert_called_with(test_db, regular_user.id, 500, ANY)
        assert bot.called
        method = bot.call_args.args[0]
        # Проверяем, что в ответе есть гиперссылка на игрока
        assert "Баланс игрока" in method.text
        assert "изменен на 500 ₽" in method.text
        assert (
            '<a href="tg://user?id=' in method.text
            or '<a href="https://t.me/' in method.text
        )

    @patch("src.handlers.find_player_by_name")
    @patch("src.handlers.update_player_and_fund_balance_atomic", return_value=True)
    @patch("src.handlers.get_player_balance")
    async def test_pay_by_name_single_match(
        self,
        mock_get_balance,
        mock_update,
        mock_find,
        admin_user,
        admin_service,
        test_db: DB,
    ):
        """Тест команды /pay по имени (одно совпадение)."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_find.return_value = [
            {"id": 777, "name": "pete", "fullname": "Peter", "balance": 0}
        ]
        mock_update.return_value = True
        mock_get_balance.return_value = {
            "id": 777,
            "name": "pete",
            "fullname": "Peter",
            "balance": 100,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=3,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/pay Peter 100",
        )

        await dp.feed_update(bot, Update(update_id=3, message=message))

        mock_find.assert_called_with(test_db, "Peter")
        mock_update.assert_called_with(test_db, 777, 100, ANY)
        assert bot.called
        method = bot.call_args.args[0]
        # Проверяем, что в ответе есть гиперссылка на игрока
        assert "Баланс игрока" in method.text
        assert "изменен на 100 ₽" in method.text
        assert '<a href="https://t.me/pete">Peter</a>' in method.text

    @patch("src.handlers.find_player_by_name")
    async def test_pay_by_name_multiple_matches(
        self, mock_find, admin_user, admin_service, test_db: DB
    ):
        """Тест команды /pay по имени (несколько совпадений -> клавиатура)."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_find.return_value = [
            {"id": 1, "name": "a1", "fullname": "Alim B.", "balance": 0},
            {"id": 2, "name": "a2", "fullname": "Alim K.", "balance": 0},
        ]

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=4,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/pay Alim 500",
        )

        await dp.feed_update(bot, Update(update_id=4, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Найдено несколько игроков" in method.text
        assert "Alim B." in method.text
        assert "<b>0 ₽</b>" in method.text
        assert isinstance(method.reply_markup, InlineKeyboardMarkup)
        buttons = method.reply_markup.inline_keyboard
        assert len(buttons) == 2
        assert buttons[0][0].text == "Alim B. (ID: 1, баланс: 0 ₽)"
        assert buttons[0][0].callback_data == "pay_select:1:500"

    @patch("src.handlers.get_player_balance")
    @patch("src.handlers.update_player_and_fund_balance_atomic", return_value=True)
    async def test_pay_by_id(
        self, mock_update, mock_get_balance, admin_user, admin_service, test_db: DB
    ):
        """Тест команды /pay по числовому ID."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        # Первый вызов для проверки существования игрока, второй для получения нового баланса
        mock_get_balance.return_value = {
            "id": 12345,
            "name": None,
            "fullname": "ID Player",
            "balance": 500,
        }
        mock_update.return_value = True

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=7,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/pay 12345 500",
        )

        await dp.feed_update(bot, Update(update_id=7, message=message))

        mock_get_balance.assert_called_with(test_db, 12345)
        mock_update.assert_called_with(test_db, 12345, 500, ANY)
        assert bot.called
        method = bot.call_args.args[0]
        # Проверяем, что в ответе есть гиперссылка на игрока
        assert "Баланс игрока" in method.text
        assert "изменен на 500 ₽" in method.text
        assert '<a href="tg://user?id=12345">ID Player</a>' in method.text


@pytest.mark.asyncio
class TestPayCallback:
    """Тесты для обработки callback_query при выборе игрока."""

    @patch("src.handlers.update_player_and_fund_balance_atomic", return_value=True)
    @patch("src.handlers.get_player_balance")
    async def test_process_pay_select(
        self, mock_get_balance, mock_update, admin_user, admin_service, test_db: DB
    ):
        """Тест выбора игрока через инлайн-кнопку."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_update.return_value = True
        mock_get_balance.return_value = {"id": 1, "fullname": "Alim B.", "balance": 500}

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        orig_message = Message(
            message_id=10,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="Выберите игрока:",
        )

        callback_query = CallbackQuery(
            id="1",
            from_user=admin_user,
            chat_instance="1",
            message=orig_message,
            data="pay_select:1:500",
        )

        await dp.feed_update(bot, Update(update_id=6, callback_query=callback_query))

        mock_update.assert_called_with(test_db, 1, 500, ANY)
        mock_get_balance.assert_called_once_with(test_db, 1)
        # Проверяем, что баланс был успешно обновлен (через логи или состояние)
        # Так как edit_text вызывается через aiogram API, мы не можем напрямую
        # проверить вызов метода бота. Достаточно убедиться, что функции
        # обновления баланса были вызваны с правильными параметрами.


@pytest.mark.asyncio
class TestPlayerCommand:
    """Тесты для команды /player."""

    @patch("src.handlers.get_player_info")
    @patch("src.handlers.ensure_player")
    async def test_player_reply_as_admin(
        self,
        mock_ensure,
        mock_get_info,
        admin_user,
        regular_user,
        admin_service,
        test_db: DB,
    ):
        """Тест /player в ответ на сообщение — карточка одного игрока."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_info.return_value = {
            "id": regular_user.id,
            "name": "regular_user",
            "fullname": "Regular User",
            "ball_donate": False,
            "balance": 100,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        reply_message = Message(
            message_id=1,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="hello",
        )
        message = Message(
            message_id=2,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player",
            reply_to_message=reply_message,
        )

        await dp.feed_update(bot, Update(update_id=2, message=message))

        mock_ensure.assert_called_once_with(
            test_db,
            user_id=regular_user.id,
            name=regular_user.username,
            fullname=regular_user.full_name,
        )
        mock_get_info.assert_called_once_with(test_db, regular_user.id)
        assert bot.called
        method = bot.call_args.args[0]
        assert "Regular User" in method.text or "regular_user" in method.text
        assert "ID:" in method.text
        assert "100 ₽" in method.text
        assert "донат" in method.text.lower()

    @patch("src.handlers.get_poll_templates")
    @patch("src.handlers.get_player_info")
    async def test_player_by_id(
        self, mock_get_info, mock_get_templates, admin_user, admin_service, test_db: DB
    ):
        """Тест /player по числовому ID."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_info.return_value = {
            "id": 12345,
            "name": "idplayer",
            "fullname": "ID Player",
            "ball_donate": True,
            "balance": 0,
        }
        mock_get_templates.return_value = [
            make_poll_template(
                "Пятница", 1, place="Зал №1", cost_per_game=1500, subs=(12345,)
            ),
            make_poll_template("Среда", 2, place="", cost=0),
        ]

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=3,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player 12345",
        )

        await dp.feed_update(bot, Update(update_id=3, message=message))

        mock_get_info.assert_called_once_with(test_db, 12345)
        mock_get_templates.assert_called_once_with(test_db)
        assert bot.called
        method = bot.call_args.args[0]
        assert "ID Player" in method.text
        assert "Абонемент: Пятница (Зал №1)" in method.text
        assert "Донат: да" in method.text

    @patch("src.handlers.get_player_info")
    @patch("src.handlers.find_player_by_name")
    async def test_player_by_name_single_match(
        self, mock_find, mock_get_info, admin_user, admin_service, test_db: DB
    ):
        """Тест /player по имени — одно совпадение."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_find.return_value = [
            {"id": 777, "name": "pete", "fullname": "Peter", "balance": 0},
        ]
        mock_get_info.return_value = {
            "id": 777,
            "name": "pete",
            "fullname": "Peter",
            "ball_donate": False,
            "balance": 0,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=4,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player Peter",
        )

        await dp.feed_update(bot, Update(update_id=4, message=message))

        mock_find.assert_called_with(test_db, "Peter")
        mock_get_info.assert_called_once_with(test_db, 777)
        assert bot.called
        method = bot.call_args.args[0]
        assert "Peter" in method.text

    @patch("src.handlers.find_player_by_name")
    async def test_player_by_name_multiple_matches(
        self, mock_find, admin_user, admin_service, test_db: DB
    ):
        """Тест /player по имени — несколько совпадений, клавиатура выбора."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_find.return_value = [
            {"id": 1, "name": "a1", "fullname": "Alim B.", "balance": 0},
            {"id": 2, "name": "a2", "fullname": "Alim K.", "balance": 0},
        ]

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=5,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player Alim",
        )

        await dp.feed_update(bot, Update(update_id=5, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Найдено несколько игроков" in method.text
        assert "Alim B." in method.text
        assert "<b>0 ₽</b>" in method.text
        assert isinstance(method.reply_markup, InlineKeyboardMarkup)
        buttons = method.reply_markup.inline_keyboard
        assert len(buttons) == 2
        assert buttons[0][0].text == "Alim B. (ID: 1, баланс: 0 ₽)"
        assert buttons[0][0].callback_data == "player_select:1"
        assert buttons[1][0].callback_data == "player_select:2"

    @patch("src.handlers.get_poll_templates")
    @patch("src.handlers.get_all_players")
    async def test_player_no_args_list_all(
        self, mock_get_all, mock_get_templates, admin_user, admin_service, test_db: DB
    ):
        """Тест /player без аргументов — список всех игроков."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_all.return_value = [
            {
                "id": 1,
                "name": "u1",
                "fullname": "User One",
                "ball_donate": False,
                "balance": -100,
            },
            {
                "id": 2,
                "name": "u2",
                "fullname": "User Two",
                "ball_donate": True,
                "balance": 0,
            },
        ]
        mock_get_templates.return_value = [
            make_poll_template("Пятница", place="Зал №1", cost_per_game=1500, subs=(2,))
        ]

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=6,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player",
        )

        await dp.feed_update(bot, Update(update_id=6, message=message))

        mock_get_all.assert_called_once_with(test_db)
        mock_get_templates.assert_called_once_with(test_db)
        assert bot.called
        method = bot.call_args.args[0]
        assert "Игроки" in method.text
        assert "User One" in method.text or "u1" in method.text
        assert "-100" in method.text
        assert "абонемент: нет" in method.text
        assert "абонемент: Пятница (Зал №1)" in method.text
        assert "мяч" in method.text.lower()

    @pytest.mark.parametrize(
        ("player_count", "name_prefix"),
        [(73, "Игрок"), (120, "Игрок"), (40, "🏐" * 64)],
        ids=["under_80_players", "over_80_players", "emoji_names"],
    )
    @patch("src.handlers.get_poll_templates")
    @patch("src.handlers.get_all_players")
    async def test_player_long_list_is_split_without_losing_players(
        self,
        mock_get_all,
        mock_get_templates,
        admin_user,
        admin_service,
        test_db: DB,
        player_count,
        name_prefix,
    ):
        """Длинный список отправляется частями с целыми HTML-ссылками."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()
        mock_get_all.return_value = [
            {
                "id": player_id,
                "name": f"player{player_id}",
                "fullname": f"{name_prefix} {player_id}",
                "ball_donate": False,
                "balance": -100,
            }
            for player_id in range(1, player_count + 1)
        ]
        mock_get_templates.return_value = [
            make_poll_template(
                "Среда <вечер>",
                place="Зал & площадка",
                cost_per_game=1500,
                subs=tuple(range(1, player_count + 1)),
            )
        ]
        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )
        register_handlers(dp, bot, test_db)
        message = Message(
            message_id=1,
            date=MagicMock(),
            chat=Chat(id=-1001234567890, type="supergroup"),
            from_user=admin_user,
            text="/player",
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        methods = [call.args[0] for call in bot.call_args_list]
        assert len(methods) > 1
        assert f"Игроки</b> ({player_count})" in methods[0].text
        player_lines = []
        for method in methods:
            assert method.parse_mode == "HTML"
            assert method.link_preview_options.is_disabled
            assert len(method.text.encode("utf-16-le")) // 2 <= 4000
            for line in method.text.splitlines():
                if line.startswith("• "):
                    assert line.count("<a ") == line.count("</a>") == 1
                    assert "абонемент: Среда &lt;вечер&gt; (Зал &amp; площадка)" in line
                    assert line.endswith("мяч: нет")
                    player_lines.append(line)
        assert len(player_lines) == player_count
        for player_id, line in enumerate(player_lines, start=1):
            assert f'<a href="https://t.me/player{player_id}">' in line
            assert f">{name_prefix} {player_id}</a>" in line

    @patch("src.handlers.get_all_players")
    async def test_player_regular_user_ignored(
        self, mock_get_all, regular_user, admin_service, test_db: DB
    ):
        """Обычный пользователь не получает ответ на /player."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        # admin_service не считает regular_user админом (кэш только admin_user)
        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=7,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="/player",
        )

        await dp.feed_update(bot, Update(update_id=7, message=message))

        mock_get_all.assert_not_called()
        assert not bot.called

    @patch("src.handlers.get_player_info")
    async def test_player_id_not_found(
        self, mock_get_info, admin_user, admin_service, test_db: DB
    ):
        """Тест /player по ID — игрок не найден."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_info.return_value = None

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=8,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/player 99999",
        )

        await dp.feed_update(bot, Update(update_id=8, message=message))

        mock_get_info.assert_called_once_with(test_db, 99999)
        assert bot.called
        method = bot.call_args.args[0]
        assert "не найден" in method.text


@pytest.mark.asyncio
class TestPlayerCallback:
    """Тесты для callback player_select."""

    @patch("src.handlers.get_player_info")
    async def test_process_player_select(
        self, mock_get_info, admin_user, admin_service, test_db: DB
    ):
        """Выбор игрока из списка — сообщение заменяется на карточку."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_info.return_value = {
            "id": 1,
            "name": "alim",
            "fullname": "Alim B.",
            "ball_donate": True,
            "balance": 500,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        orig_message = Message(
            message_id=10,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="Выберите игрока:",
        )
        callback_query = CallbackQuery(
            id="1",
            from_user=admin_user,
            chat_instance="1",
            message=orig_message,
            data="player_select:1",
        )

        mock_edit_text = AsyncMock()
        with patch.object(Message, "edit_text", mock_edit_text):
            await dp.feed_update(
                bot, Update(update_id=9, callback_query=callback_query)
            )

        mock_get_info.assert_called_once_with(test_db, 1)
        mock_edit_text.assert_called_once()
        # Текст передаётся первым позиционным аргументом
        text = (
            mock_edit_text.call_args.args[0]
            if mock_edit_text.call_args.args
            else mock_edit_text.call_args.kwargs.get("text", "")
        )
        assert "Alim B." in text
        assert "500 ₽" in text
        assert "Донат" in text and "да" in text

    @patch("src.utils.asyncio.sleep", new_callable=AsyncMock)
    @patch("src.handlers.get_player_info")
    async def test_process_player_select_retries_callback_answer_on_network_error(
        self, mock_get_info, mock_sleep, admin_user, admin_service, test_db: DB
    ):
        """Callback answer должен ретраиться и не ронять update при сетевой ошибке."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_info.return_value = {
            "id": 1,
            "name": "alim",
            "fullname": "Alim B.",
            "ball_donate": True,
            "balance": 500,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        orig_message = Message(
            message_id=10,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="Выберите игрока:",
        )
        callback_query = CallbackQuery(
            id="1",
            from_user=admin_user,
            chat_instance="1",
            message=orig_message,
            data="player_select:1",
        )

        mock_edit_text = AsyncMock()
        mock_answer = AsyncMock(side_effect=[OSError("network"), True])

        with (
            patch.object(Message, "edit_text", mock_edit_text),
            patch.object(CallbackQuery, "answer", mock_answer),
        ):
            await dp.feed_update(
                bot, Update(update_id=10, callback_query=callback_query)
            )

        mock_get_info.assert_called_once_with(test_db, 1)
        mock_edit_text.assert_called_once()
        assert mock_answer.await_count == 2
        mock_sleep.assert_awaited_once()


@pytest.mark.asyncio
class TestBallDonateCommand:
    """Тесты для команды /ball_donate."""

    @patch("src.handlers.get_player_info")
    @patch("src.handlers.toggle_player_ball_donate")
    @patch("src.handlers.ensure_player")
    async def test_ball_donate_reply_toggles_player(
        self,
        mock_ensure,
        mock_toggle,
        mock_get_info,
        admin_user,
        regular_user,
        admin_service,
        test_db: DB,
    ):
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_toggle.return_value = True
        mock_get_info.return_value = {
            "id": regular_user.id,
            "name": "regular_user",
            "fullname": "Regular User",
            "ball_donate": True,
            "balance": 100,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        reply_message = Message(
            message_id=20,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="hello",
        )
        message = Message(
            message_id=21,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/ball_donate",
            reply_to_message=reply_message,
        )

        await dp.feed_update(bot, Update(update_id=21, message=message))

        mock_ensure.assert_called_once_with(
            test_db,
            user_id=regular_user.id,
            name=regular_user.username,
            fullname=regular_user.full_name,
        )
        mock_toggle.assert_called_once_with(test_db, regular_user.id)
        mock_get_info.assert_called_once_with(test_db, regular_user.id)
        method = bot.call_args.args[0]
        assert "Regular User" in method.text or "regular_user" in method.text
        assert "донат мяча включён" in method.text.lower()
        assert "Донат: <b>да</b>" in method.text

    @patch("src.handlers.get_player_info")
    @patch("src.handlers.toggle_player_ball_donate")
    @patch("src.handlers.find_player_by_name")
    async def test_ball_donate_by_name_toggles_player(
        self,
        mock_find,
        mock_toggle,
        mock_get_info,
        admin_user,
        admin_service,
        test_db: DB,
    ):
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_find.return_value = [
            {"id": 777, "name": "pete", "fullname": "Peter", "balance": 0},
        ]
        mock_toggle.return_value = False
        mock_get_info.return_value = {
            "id": 777,
            "name": "pete",
            "fullname": "Peter",
            "ball_donate": False,
            "balance": 0,
        }

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=22,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="/ball_donate Peter",
        )

        await dp.feed_update(bot, Update(update_id=22, message=message))

        mock_find.assert_called_once_with(test_db, "Peter")
        mock_toggle.assert_called_once_with(test_db, 777)
        mock_get_info.assert_called_once_with(test_db, 777)
        method = bot.call_args.args[0]
        assert "Peter" in method.text
        assert "донат мяча выключен" in method.text.lower()
        assert "Донат: <b>нет</b>" in method.text

    async def test_ball_donate_regular_user_ignored(
        self, regular_user, admin_service, test_db: DB
    ):
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": MagicMock(),
            }
        )

        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=23,
            date=MagicMock(),
            chat=chat,
            from_user=regular_user,
            text="/ball_donate",
        )

        await dp.feed_update(bot, Update(update_id=23, message=message))

        assert not bot.called


@pytest.mark.asyncio
class TestPollIntegration:
    """Тест интеграции регистрации игрока при голосовании."""

    @patch("src.handlers.ensure_player")
    async def test_poll_answer_registers_player(
        self, mock_ensure, regular_user, admin_service, test_db: DB
    ):
        """Проверка, что при голосовании игрок автоматически попадает в БД."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        poll_service = MagicMock(spec=PollService)
        poll_service.has_poll.return_value = True
        poll_service.get_poll_data.return_value = MagicMock(subs=[])

        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(),
                "poll_service": poll_service,
            }
        )

        register_handlers(dp, bot, test_db)

        poll_answer = PollAnswer(
            poll_id="poll123",
            user=regular_user,
            option_ids=[0],
            option_persistent_ids=["0"],
        )

        await dp.feed_update(bot, Update(update_id=8, poll_answer=poll_answer))

        mock_ensure.assert_called_once_with(
            test_db,
            user_id=regular_user.id,
            name=regular_user.username,
            fullname=regular_user.full_name,
        )
