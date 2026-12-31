"""Сервис для управления состоянием бота."""

import logging

from pydantic import BaseModel, ConfigDict, ValidationError

from .. import db2
from ..db2 import BOT_STATE_KEY, DB
from .state import StateError, invalid_state, require_state

logger = logging.getLogger(__name__)


class BotState(BaseModel):
    """Типизированное состояние бота."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    bot_enabled: bool
    chat_id: int


class BotStateService:
    """Сервис для управления состоянием бота."""

    def __init__(self, db: DB, default_chat_id: int) -> None:
        self._db = db
        # Только отсутствие ключа означает первый запуск. Даже JSON null или
        # неполная запись не должны включать остановленного администрацией бота.
        initial = BotState(bot_enabled=True, chat_id=default_chat_id)
        stored = require_state(
            BOT_STATE_KEY, db2.load_state(db, BOT_STATE_KEY, default=initial)
        )
        try:
            self._state = BotState.model_validate(stored)
        except ValidationError as error:
            raise StateError(
                BOT_STATE_KEY, invalid_state(BOT_STATE_KEY, error)
            ) from None

        # При смене группы конфигурация главнее старого ID, но не флага /stop.
        if self._state.chat_id != default_chat_id:
            self.set_chat_id(default_chat_id)

    def _save(self, state: BotState) -> None:
        require_state(
            BOT_STATE_KEY, db2.save_state(self._db, BOT_STATE_KEY, state.model_dump())
        )
        self._state = state

    def persist_state(self) -> None:
        """Сохранить состояние бота в базу данных."""
        self._save(self._state)

    def is_enabled(self) -> bool:
        return self._state.bot_enabled

    def set_enabled(self, value: bool) -> None:
        old_value = self._state.bot_enabled
        self._save(BotState(bot_enabled=value, chat_id=self._state.chat_id))
        if old_value != value:
            logger.info("Состояние бота изменено: enabled=%s", value)

    def get_chat_id(self) -> int:
        return self._state.chat_id

    def set_chat_id(self, value: int) -> None:
        old_value = self._state.chat_id
        self._save(BotState(bot_enabled=self._state.bot_enabled, chat_id=value))
        if old_value != value:
            logger.info("Chat ID изменен: %s -> %s", old_value, value)
