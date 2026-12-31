"""Тесты для кассы, оплаты залов, /restore и расчёта абонементов."""

from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from returns.result import Failure, Result, Success

from src.db2 import (
    DB,
    add_transaction,
    ensure_player,
    get_fund_balance,
    get_player_balance,
    get_poll_templates,
    get_unpaid_halls,
    record_hall_payment,
    save_poll_template,
    update_fund_balance,
    update_player_balance,
)
from src.types import ConstraintKind, ConstraintViolation
from tests.poll_templates import make_poll_template

# Регистрация команд и расчёты нужны лишь интеграционным сценариям.
lazy from src.handlers import register_handlers
lazy from src.services import AdminService, BotStateService, PollService
lazy from src.services.poll_service import calculate_subscription

# ── DB-level fund tests ─────────────────────────────────────────────────────


def _get_poll_template_id(db: DB, name: str) -> Result[int, str]:
    row = db.conn.execute(
        "SELECT id FROM poll_templates WHERE name = ?",
        (name,),
    ).fetchone()
    if row:
        return Success(int(row[0]))
    return Failure(f"Template '{name}' not found")


class TestFundBalance:
    """Тесты для функций кассы в БД."""

    def test_fund_balance_default_zero(self, test_db: DB):
        """Касса инициализируется с нулевым балансом."""
        assert get_fund_balance(test_db) == Success(0)

    def test_update_fund_balance_increment(self, test_db: DB):
        """Пополнение кассы увеличивает баланс."""
        update_fund_balance(test_db, 500)
        assert get_fund_balance(test_db).unwrap() == 500

    def test_update_fund_balance_decrement(self, test_db: DB):
        """Списание с кассы уменьшает баланс."""
        update_fund_balance(test_db, 1000)
        update_fund_balance(test_db, -300)
        assert get_fund_balance(test_db).unwrap() == 700

    def test_update_fund_balance_multiple(self, test_db: DB):
        """Несколько последовательных изменений кассы корректны."""
        update_fund_balance(test_db, 100)
        update_fund_balance(test_db, 200)
        update_fund_balance(test_db, -50)
        assert get_fund_balance(test_db).unwrap() == 250

    def test_fund_can_go_negative(self, test_db: DB):
        """Касса может уйти в минус."""
        update_fund_balance(test_db, -500)
        assert get_fund_balance(test_db).unwrap() == -500


# ── DB-level hall payment tests ──────────────────────────────────────────────


class TestHallPayments:
    """Тесты для оплаты залов."""

    def _create_paid_template(
        self,
        test_db: DB,
        name: str = "Пятница",
        cost_per_game: int = 1500,
    ):
        save_poll_template(
            test_db,
            {
                "name": name,
                "message": f"Игра {name}",
                "cost": 150,
                "cost_per_game": cost_per_game,
            }
        )

    def test_get_unpaid_halls_returns_paid_only(self, test_db: DB):
        """get_unpaid_halls возвращает только залы с cost_per_game > 0."""
        self._create_paid_template(test_db, "Пятница", cost_per_game=1500)
        self._create_paid_template(test_db, "Среда", cost_per_game=0)

        unpaid = get_unpaid_halls(test_db, "2026-02").unwrap()
        assert len(unpaid) == 1
        assert unpaid[0]["name"] == "Пятница"

    def test_get_unpaid_halls_excludes_paid(self, test_db: DB):
        """Оплаченные залы не возвращаются."""
        self._create_paid_template(test_db, "Пятница", cost_per_game=1500)
        self._create_paid_template(test_db, "Понедельник", cost_per_game=1000)

        record_hall_payment(
            test_db,
            _get_poll_template_id(test_db, "Пятница").unwrap(),
            "2026-02",
            6000,
        )

        unpaid = get_unpaid_halls(test_db, "2026-02").unwrap()
        assert len(unpaid) == 1
        assert unpaid[0]["name"] == "Понедельник"

    def test_record_hall_payment_success(self, test_db: DB):
        """Запись оплаты зала успешна."""
        self._create_paid_template(test_db, "Пятница")

        result = record_hall_payment(
            test_db,
            _get_poll_template_id(test_db, "Пятница").unwrap(),
            "2026-02",
            6000,
        )
        assert result == Success(None)

    def test_record_hall_payment_duplicate_fails(self, test_db: DB):
        """Повторная оплата того же зала за тот же месяц не проходит."""
        self._create_paid_template(test_db, "Пятница")
        poll_template_id = _get_poll_template_id(test_db, "Пятница").unwrap()
        assert record_hall_payment(test_db, poll_template_id, "2026-02", 6000) == Success(None)
        expectedFailure = Failure(
            ConstraintViolation(
                kind=ConstraintKind.UNIQUE,
                operation="record_hall_payment",
                detail="UNIQUE constraint failed: hall_payments.poll_template_id, hall_payments.month",
            ))
        assert record_hall_payment(test_db, poll_template_id, "2026-02", 6000) == expectedFailure

    def test_different_months_allowed(self, test_db: DB):
        """Оплата одного зала за разные месяцы допустима."""
        self._create_paid_template(test_db, "Пятница")
        poll_template_id = _get_poll_template_id(test_db, "Пятница").unwrap()
        assert record_hall_payment(test_db, poll_template_id, "2026-02", 6000) == Success(None)
        assert record_hall_payment(test_db, poll_template_id, "2026-03", 6000) == Success(None)

    def test_all_halls_paid(self, test_db: DB):
        """Если все залы оплачены, get_unpaid_halls возвращает пустой список."""
        self._create_paid_template(test_db, "Пятница", cost_per_game=1500)
        poll_template_id = _get_poll_template_id(test_db, "Пятница").unwrap()
        record_hall_payment(test_db, poll_template_id, "2026-02", 6000)
        unpaid = get_unpaid_halls(test_db, "2026-02").unwrap()
        assert len(unpaid) == 0


# ── DB-level cost_per_game tests ─────────────────────────────────────────────


class TestMonthlyCost:
    """Тесты для поля cost_per_game в poll_templates."""

    def test_omitted_rent_does_not_create_a_hall_payment(self, test_db: DB) -> None:
        # Если аренда не задана, новый зал не должен попасть в список
        # неоплаченных из-за ненулевой цены, подставленной при сохранении.
        hall_id = save_poll_template(
            test_db, {"name": "Среда", "message": "Игра"}
        ).unwrap()
        row = test_db.conn.execute(
            "SELECT cost_per_game FROM poll_templates WHERE id = ?", (hall_id,)
        ).fetchone()
        assert row["cost_per_game"] == 0
        assert get_unpaid_halls(test_db, "2026-02") == Success([])

    def test_omitted_rent_does_not_charge_subscribers(self, test_db: DB) -> None:
        # Аренда необязательна на входе, но не в результате чтения. В расчёт
        # должен прийти сохранённый ноль, и даже при наличии голоса списания нет.
        save_poll_template(
            test_db, {"name": "Среда", "message": "Бесплатная игра", "game_day": "wed"}
        ).unwrap()
        halls = get_poll_templates(test_db).unwrap()
        assert halls[0]["cost_per_game"] == 0

        result = calculate_subscription(halls, {"Среда": {1}}, target_month="2026-02")
        assert result.paid_polls == []
        assert result.subscriber_charges == []

    def test_cost_per_game_saved(self, test_db: DB):
        """cost_per_game сохраняется корректно."""
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "cost_per_game": 1500,
            }
        )
        row = test_db.conn.execute(
            "SELECT cost_per_game FROM poll_templates WHERE name = 'Пятница'"
        ).fetchone()
        assert row["cost_per_game"] == 1500

    def test_cost_per_game_exists_in_current_schema(self, test_db: DB):
        """Проверка, что актуальная схема сразу содержит cost_per_game."""
        cursor = test_db.conn.execute("PRAGMA table_info(poll_templates)")
        columns = [row[1] for row in cursor.fetchall()]
        assert "cost_per_game" in columns


# ── DB-level transaction tests ───────────────────────────────────────────────


class TestTransactionLogging:
    """Тесты для логирования транзакций."""

    def test_transaction_created(self, test_db: DB):
        """Транзакция создаётся с правильными данными."""
        ensure_player(test_db, user_id=100, name="test", fullname="Test Player")
        add_transaction(test_db, 100, 500, "Оплата (admin: @admin)")

        rows = test_db.conn.execute(
            "SELECT * FROM transactions WHERE player_id = 100"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["amount"] == 500
        assert rows[0]["description"] == "Оплата (admin: @admin)"

    def test_transaction_with_poll_name(self, test_db: DB):
        """Транзакция с привязкой к опросу."""
        ensure_player(test_db, user_id=101, name="test2", fullname="Test 2")
        save_poll_template(test_db, {"name": "Пятница", "message": "Игра"})
        poll_template_id = _get_poll_template_id(test_db, "Пятница").unwrap()
        add_transaction(
            test_db,
            101,
            -150,
            "Зал: Пятница (08.02.2026)",
            poll_template_id=poll_template_id,
            poll_name_snapshot="Пятница",
        )

        row = test_db.conn.execute(
            "SELECT * FROM transactions WHERE player_id = 101"
        ).fetchone()
        assert row["poll_template_id"] == poll_template_id
        assert row["poll_name_snapshot"] == "Пятница"
        assert row["amount"] == -150


# ── Handler-level /pay tests (fund tracking) ────────────────────────────────


@pytest.mark.asyncio
class TestPayFundTracking:
    """/pay должен обновлять кассу и создавать транзакцию."""

    @patch("src.handlers.get_fund_balance", return_value=0)
    @patch("src.handlers.update_player_and_transaction_atomic", return_value=True)
    @patch("src.handlers.get_player_balance")
    @patch("src.handlers.ensure_player")
    async def test_restore_does_not_update_fund(
        self,
        mock_ensure: MagicMock,
        mock_get_balance: MagicMock,
        mock_update_balance: MagicMock,
        mock_get_fund: MagicMock,
        admin_user: User,
        regular_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """/restore не вызывает update_fund_balance."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_balance.return_value = {
            "id": regular_user.id,
            "name": "regular_user",
            "fullname": "Regular User",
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
            text="/restore 150",
            reply_to_message=reply_message,
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        mock_update_balance.assert_called_once_with(test_db, regular_user.id, 150, ANY)
        mock_get_fund.assert_not_called()

    @patch("src.handlers.get_fund_balance", return_value=0)
    @patch("src.handlers.update_player_and_transaction_atomic", return_value=True)
    @patch("src.handlers.get_player_balance")
    @patch("src.handlers.ensure_player")
    async def test_restore_shows_no_fund_change(
        self,
        mock_ensure: MagicMock,
        mock_get_balance: MagicMock,
        mock_update_balance: MagicMock,
        mock_get_fund: MagicMock,
        admin_user: User,
        regular_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """Ответ /restore содержит 'Касса не изменена'."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_balance.return_value = {
            "id": regular_user.id,
            "name": "regular_user",
            "fullname": "Regular User",
            "balance": 150,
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
            text="/restore 150",
            reply_to_message=reply_message,
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Касса не изменена" in method.text
        assert "восстановлен" in method.text


# ── Handler-level /pay Оплата зала tests ─────────────────────────────────────


@pytest.mark.asyncio
class TestHallPaymentHandler:
    """Тесты для /pay Оплата зала."""

    @patch("src.handlers.get_unpaid_halls")
    @patch("src.handlers.get_fund_balance", return_value=5000)
    async def test_hall_payment_shows_unpaid(
        self,
        mock_get_fund: MagicMock,
        mock_get_unpaid: MagicMock,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """При /pay Оплата зала показываются неоплаченные залы."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        # Расписание со звёздочкой даёт четыре игры независимо от текущего
        # месяца, поэтому кнопка должна показывать ровно 6000 рублей.
        mock_get_unpaid.return_value = [
            make_poll_template(
                "Пятница", 1, place="Зал №1", cost_per_game=1500, game_day="*"
            ),
            make_poll_template(
                "Понедельник", 2, place="Зал №2", cost_per_game=1000, game_day="*"
            ),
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
            text="/pay Оплата зала",
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Неоплаченные залы" in method.text
        assert isinstance(method.reply_markup, InlineKeyboardMarkup)
        buttons = method.reply_markup.inline_keyboard
        assert len(buttons) == 2
        assert "6000" in buttons[0][0].text
        assert buttons[0][0].callback_data is not None
        current_month = __import__("datetime").datetime.now().strftime("%Y-%m")
        assert buttons[0][0].callback_data == f"hall_pay:1:{current_month}"

    @patch("src.handlers.get_unpaid_halls", return_value=[])
    async def test_hall_payment_all_paid(
        self,
        mock_get_unpaid: MagicMock,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """Если все залы оплачены — сообщение об этом."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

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
            text="/pay Оплата зала",
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Все залы" in method.text and "оплачены" in method.text

    @patch("src.handlers.get_unpaid_halls")
    @patch("src.handlers.get_fund_balance", return_value=5000)
    async def test_hall_payment_case_insensitive(
        self,
        mock_get_fund: MagicMock,
        mock_get_unpaid: MagicMock,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """/pay ОПЛАТА ЗАЛА (в верхнем регистре) тоже работает."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

        mock_get_unpaid.return_value = [
            make_poll_template(
                "Пятница", place="Зал №1", cost_per_game=1500, game_day="fri"
            ),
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
            text="/pay ОПЛАТА ЗАЛА",
        )

        await dp.feed_update(bot, Update(update_id=1, message=message))

        assert bot.called
        method = bot.call_args.args[0]
        assert "Неоплаченные залы" in method.text

    async def test_hall_payment_callback_creates_admin_player_if_missing(
        self,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """Оплата зала через callback не должна падать, если админ ещё не игрок (не в БД)"""
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "place": "Зал №1",
                "cost": 150,
                "cost_per_game": 1500,
            }
        )
        update_fund_balance(test_db, 7000)

        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()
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
            message_id=10,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="Выберите зал",
        )
        callback_query = CallbackQuery(
            id="hall-pay-1",
            from_user=admin_user,
            chat_instance="ci",
            data="hall_pay:1:2026-04",
            message=message,
        )

        await dp.feed_update(bot, Update(update_id=10, callback_query=callback_query))

        assert get_player_balance(test_db, admin_user.id) == Success(0)
        assert get_fund_balance(test_db) == Success(1000)
        row = test_db.conn.execute(
            "SELECT amount FROM transactions WHERE player_id = ?",
            (admin_user.id,),
        ).fetchone()
        assert row is not None
        assert int(row[0]) == -6000

    @patch("src.handlers.record_hall_payment_atomic", return_value="error")
    @patch("src.handlers.get_poll_templates")
    async def test_hall_payment_callback_reports_generic_failure(
        self,
        mock_get_templates: MagicMock,
        mock_record_payment: MagicMock,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """Не-дубликатная ошибка оплаты не должна маскироваться под already paid."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()
        dp.workflow_data.update(
            {
                "admin_service": admin_service,
                "bot_state_service": MagicMock(spec=BotStateService),
                "poll_service": MagicMock(spec=PollService),
                "scheduler": MagicMock(),
            }
        )
        mock_get_templates.return_value = [
            make_poll_template(
                "Пятница", place="Зал №1", cost_per_game=1500, game_day="fri"
            ),
        ]
        register_handlers(dp, bot, test_db)

        chat = Chat(id=-1001234567890, type="supergroup")
        message = Message(
            message_id=11,
            date=MagicMock(),
            chat=chat,
            from_user=admin_user,
            text="Выберите зал",
        )
        callback_query = CallbackQuery(
            id="hall-pay-2",
            from_user=admin_user,
            chat_instance="ci",
            data="hall_pay:1:2026-04",
            message=message,
        )

        await dp.feed_update(bot, Update(update_id=11, callback_query=callback_query))

        mock_record_payment.assert_called_once_with(
            test_db, admin_user.id, 1, "2026-04", 6000, "Пятница"
        )
        method = bot.call_args.args[0]
        assert "Не удалось оплатить зал" in (method.text or "")


# ── Handler-level /balance fund display ──────────────────────────────────────


@pytest.mark.asyncio
class TestBalanceFundDisplay:
    """/balance для админа показывает кассу."""

    @patch("src.handlers.get_fund_balance", return_value=3500)
    @patch("src.handlers.get_players_with_balance", return_value=[])
    async def test_balance_shows_fund(
        self,
        mock_get_players: MagicMock,
        mock_get_fund: MagicMock,
        admin_user: User,
        admin_service: AdminService,
        test_db: DB,
    ) -> None:
        """Администратор видит баланс кассы в ответе /balance."""
        bot = AsyncMock(spec=Bot)
        dp = Dispatcher()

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
        assert "Касса" in method.text
        assert "3500" in method.text


# ── Subscription calculation tests (unit) ────────────────────────────────────


class TestSubscriptionCalculation:
    """Тесты для расчёта абонемента (DB-уровень, без Telegram API)."""

    def test_subscription_deducts_from_balance(self, test_db: DB):
        """Списание абонемента уменьшает баланс подписчика."""
        user_id = 100
        ensure_player(test_db, user_id=user_id, name="test", fullname="Test Player").unwrap()

        # Списываем цену абонемента (в новой модели — 400-500₽ за зал)
        per_person = 450
        update_player_balance(test_db, user_id, -per_person).unwrap()

        player = get_player_balance(test_db, user_id).unwrap()
        assert player == -450

    def test_subscription_fund_not_changed(self, test_db: DB):
        """При списании абонемента касса НЕ меняется."""
        update_fund_balance(test_db, 2000)  # начальная касса

        user_id = 100
        ensure_player(test_db, user_id=user_id, name="test", fullname="Test Player").unwrap()

        # Имитируем списание абонемента (баланс минусуется, касса нет)
        update_player_balance(test_db, user_id, -450).unwrap()

        assert get_fund_balance(test_db).unwrap() == 2000  # касса не изменилась

    def test_subscription_combo_deducts_from_balance(self, test_db: DB):
        """Подписчик на 2 зала (комбо) — списание комбо-цены."""
        # Комбо-цена = price_per_hall * 1.7 ≈ 770₽
        combo_price = 770

        user_id = 200
        ensure_player(test_db, user_id=user_id, name="sub_user", fullname="Sub User").unwrap()
        update_player_balance(test_db, user_id, -combo_price).unwrap()

        player = get_player_balance(test_db, user_id).unwrap()
        assert player == -770


# ── Integration test: full pay → fund → hall payment flow ────────────────────


class TestFullPaymentFlow:
    """Интеграционный тест: полный цикл оплаты."""

    def test_casual_payment_flow(self, test_db: DB):
        """Полный цикл: списание за игру → оплата → оплата зала."""

        # Настройка
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "cost": 150,
                "cost_per_game": 1500,
            }
        )
        user_id = 100
        ensure_player(test_db, user_id=user_id, name="casual", fullname="Casual Player").unwrap()
        update_fund_balance(test_db, 0).unwrap()

        # 1. Автоматическое списание за игру (бот делает при закрытии голосования)
        update_player_balance(test_db, user_id, -150).unwrap()
        poll_template_id = _get_poll_template_id(test_db, "Пятница").unwrap()
        add_transaction(
            test_db,
            user_id,
            -150,
            "Зал: Пятница (07.02.2026)",
            poll_template_id=poll_template_id,
            poll_name_snapshot="Пятница",
        ).unwrap()

        player = get_player_balance(test_db, user_id).unwrap()
        assert player == -150
        assert get_fund_balance(test_db).unwrap() == 0  # Касса не меняется

        # 2. Игрок оплачивает через /pay
        update_player_balance(test_db, user_id, 150)
        update_fund_balance(test_db, 150)
        add_transaction(test_db, user_id, 150, "Оплата (admin: @admin)").unwrap()

        player = get_player_balance(test_db, user_id).unwrap()
        assert player == 0
        assert get_fund_balance(test_db).unwrap() == 150  # Касса увеличилась

        # 3. Оплата зала из кассы
        record_hall_payment(test_db, poll_template_id, "2026-02", 6000)
        update_fund_balance(test_db, -6000).unwrap()

        assert get_fund_balance(test_db).unwrap() == -5850  # Касса ушла в минус
        unpaid = get_unpaid_halls(test_db, "2026-02").unwrap()
        assert len(unpaid) == 0  # Зал оплачен

    def test_restore_does_not_affect_fund(self, test_db: DB):
        """Восстановление баланса не влияет на кассу."""

        update_fund_balance(test_db, 0).unwrap()

        user_id = 200
        ensure_player(test_db, user_id=user_id, name="noshow", fullname="No Show").unwrap()

        # Списание за игру
        update_player_balance(test_db, user_id, -150)
        add_transaction(test_db, user_id, -150, "Зал: Пятница (07.02.2026)").unwrap()

        # Восстановление (/restore)
        update_player_balance(test_db, user_id, 150).unwrap()
        add_transaction(test_db, user_id, 150, "Восстановление (admin: @admin)").unwrap()
        # НЕ вызываем update_fund_balance!

        player = get_player_balance(test_db, user_id).unwrap()
        assert player == 0
        assert get_fund_balance(test_db).unwrap() == 0  # Касса не изменилась

    def test_subscription_then_hall_payment(self, test_db: DB):
        """Абонемент списывается с баланса, затем зал оплачивается из кассы."""
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "cost": 150,
                "cost_per_game": 1500,
            }
        )

        # Касса накопилась от предыдущих оплат
        update_fund_balance(test_db, 2000).unwrap()

        # Подписчики: 10 человек
        num_subs = 10
        for i in range(num_subs):
            uid = 1000 + i
            ensure_player(test_db,user_id=uid, name=f"sub{i}", fullname=f"Sub {i}").unwrap()

        # В новой модели цена абонемента — 400-500₽ за зал (единая)
        per_person = 450  # примерная цена

        # Списание с подписчиков (касса НЕ меняется)
        for i in range(num_subs):
            uid = 1000 + i
            update_player_balance(test_db, uid, -per_person).unwrap()
            add_transaction(test_db, uid, -per_person, "Абонемент: Пятница (2026-03)").unwrap()

        assert get_fund_balance(test_db).unwrap() == 2000  # Касса не изменилась

        # Оплата зала из кассы
        record_hall_payment(test_db, _get_poll_template_id(test_db, "Пятница").unwrap(), "2026-03", 6000)
        update_fund_balance(test_db, -6000).unwrap()

        assert get_fund_balance(test_db).unwrap() == -4000

        # Подписчики оплачивают свои долги
        for i in range(num_subs):
            uid = 1000 + i
            update_player_balance(test_db, uid, per_person).unwrap()
            update_fund_balance(test_db, per_person).unwrap()

        assert get_fund_balance(test_db).unwrap() == 2000 + (per_person * num_subs) - 6000
