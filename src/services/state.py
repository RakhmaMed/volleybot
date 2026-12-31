"""Ошибки чтения и записи состояния на границе сервисов."""

from pydantic import ValidationError
from returns.result import Failure, Success

from ..types import DBError, DBResult, InvalidData


class StateError(RuntimeError):
    """Сервис не может продолжать работу с неподтверждённым состоянием."""

    def __init__(self, key: str, error: DBError) -> None:
        self.error = error
        super().__init__(f"{key}: {error}")


def require_state[T](key: str, result: DBResult[T]) -> T:
    # Конструктор и обработчики жизненного цикла не возвращают Result.
    # Ошибка должна прервать запуск или запись, не потеряв причину из DB API.
    match result:
        case Success(value):
            return value
        case Failure(error):
            raise StateError(key, error)
        case _:
            raise TypeError(f"{key}: ожидался DBResult")


def invalid_state(field: str, error: ValueError) -> InvalidData:
    # Pydantic по умолчанию включает в текст ошибки сами голоса и имена.
    if isinstance(error, ValidationError):
        first = error.errors(include_input=False, include_url=False)[0]
        path = ".".join(map(str, first["loc"]))
        return InvalidData(f"{field}.{path}" if path else field, first["msg"])
    return InvalidData(field, str(error))
