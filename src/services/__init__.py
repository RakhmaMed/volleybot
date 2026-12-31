"""Сервисы для управления состоянием приложения."""

from .admin_service import AdminService

# Для проверки прав не нужны ни состояние бота, ни обработка опросов.
# Загружаем их зависимости только при обращении к соответствующему сервису.
lazy from .bot_state_service import BotStateService
lazy from .poll_service import PollService

__all__ = ["AdminService", "BotStateService", "PollService"]
