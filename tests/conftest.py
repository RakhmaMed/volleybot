"""Конфигурация pytest и общие фикстуры."""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aiogram import Bot
from aiogram.types import User

from src.db2 import DB
from src.db_schema import create_database

# Тесты хранилища не должны загружать приложение ради фикстуры прав доступа.
lazy from src.services import AdminService


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    path = tmp_path / "volleybot.db"
    create_database(path)
    return path


@pytest.fixture(autouse=True)
def use_temp_db(monkeypatch: pytest.MonkeyPatch, temp_db: Path) -> None:
    """Даже при запуске точки входа тест не должен открыть рабочую БД."""
    monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(temp_db))


@pytest.fixture(params=(9, 10), ids=("v9", "v10"))
def baseline_version(request: pytest.FixtureRequest) -> int:
    return request.param


@pytest.fixture
def baseline_db(tmp_path: Path, baseline_version: int) -> Path:
    """Старая БД собирается по зафиксированным SQL без вызовов приложения."""
    path = tmp_path / f"source-v{baseline_version}.db"
    fixtures = Path(__file__).parent / "fixtures"
    scripts = [
        "schema_common.sql",
        f"schema_v{baseline_version}.sql",
        "sample_data.sql",
    ]
    if baseline_version == 10:
        scripts.append("sample_data_v10.sql")

    with closing(sqlite3.connect(path)) as source:
        source.execute("PRAGMA foreign_keys = ON")
        for script in scripts:
            source.executescript((fixtures / script).read_text(encoding="utf-8"))
        assert source.execute("PRAGMA user_version").fetchone() == (baseline_version,)
        assert source.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert source.execute("PRAGMA foreign_key_check").fetchall() == []
    return path


@pytest.fixture
def test_db(temp_db: Path) -> Iterator[DB]:
    with closing(DB(temp_db, logging.getLogger(__name__))) as database:
        yield database


@pytest.fixture
def mock_bot() -> Bot:
    """Создаёт мок-объект бота."""
    bot = MagicMock(spec=Bot)
    bot.token = "test_token"
    return bot


@pytest.fixture
def admin_user() -> User:
    """Создаёт пользователя-администратора."""
    return User(
        id=123456789,
        is_bot=False,
        first_name="Test",
        last_name="Admin",
        username="test_admin",
        language_code="ru",
    )


@pytest.fixture
def admin_service(admin_user: User) -> AdminService:
    """Создаёт сервис администраторов с предзаполненным кэшем."""
    service = AdminService(default_chat_id=-1001234567890)
    # Предзаполняем кэш администраторами для тестов
    service._admin_cache[-1001234567890] = {admin_user.id}
    service._cache_updated_at[-1001234567890] = float("inf")  # Никогда не истекает
    return service


@pytest.fixture
def regular_user() -> User:
    """Создаёт обычного пользователя."""
    return User(
        id=987654321,
        is_bot=False,
        first_name="Regular",
        last_name="User",
        username="regular_user",
        language_code="ru",
    )


@pytest.fixture
def mock_scheduler() -> MagicMock:
    """Создаёт мок-объект планировщика."""
    scheduler = MagicMock()
    scheduler.get_jobs.return_value = []
    return scheduler
