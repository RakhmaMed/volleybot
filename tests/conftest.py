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

from src.db2 import DB, _create_fund_balance
from src.services import AdminService


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Оба API должны открывать один и тот же временный файл, а не рабочую БД."""
    db_path = tmp_path / "volleybot.db"
    monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(db_path))
    return db_path


@pytest.fixture(params=(9, 10), ids=("v9", "v10"))
def baseline_version(request: pytest.FixtureRequest, temp_db: Path) -> int:
    """Кладёт в temp_db копию исходной БД и возвращает версию до открытия ботом."""
    version: int = request.param
    fixtures = Path(__file__).parent / "fixtures"
    scripts = ["schema_common.sql", f"schema_v{version}.sql", "sample_data.sql"]
    if version == 10:
        scripts.append("sample_data_v10.sql")

    # Оба API могут изменить схему при открытии. Собираем эталон без них,
    # а каждому тесту отдаём отдельную копию, даже если он меняет деньги.
    with closing(sqlite3.connect(":memory:")) as source:
        source.execute("PRAGMA foreign_keys = ON")
        for script in scripts:
            source.executescript((fixtures / script).read_text(encoding="utf-8"))
        assert source.execute("PRAGMA user_version").fetchone() == (version,)
        assert source.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert source.execute("PRAGMA foreign_key_check").fetchall() == []
        with closing(sqlite3.connect(temp_db)) as copy:
            source.backup(copy)
    return version


@pytest.fixture
def test_db(temp_db: Path) -> Iterator[DB]:
    database = DB(str(temp_db), logging.getLogger(__name__))
    _create_fund_balance(database, 0)
    try:
        yield database
    finally:
        database.close()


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
