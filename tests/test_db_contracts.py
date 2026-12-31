"""Что потребитель DB2 может отличить, не разбирая тексты ошибок SQLite."""

import json
import sqlite3
from typing import get_type_hints

import pytest
from returns.result import Failure, Success

from src import db2
from src.types import (
    AlreadyExists,
    ConstraintKind,
    ConstraintViolation,
    InvalidData,
    NotFound,
    PollTemplateInput,
    StorageFailure,
)


def test_optional_search_and_required_game(test_db: db2.DB) -> None:
    # Перед созданием опроса отсутствие открытой игры штатно. При обработке
    # конкретного Telegram ID отсутствие игры уже не позволяет выполнить запрос.
    assert db2.get_open_monthly_game(test_db) == Success(None)
    assert db2.get_open_game_by_template_id(test_db, 1) == Success(None)
    assert db2.get_open_games(test_db) == Success([])
    assert db2.get_game(test_db, "unknown") == Failure(NotFound("game", "unknown"))

    # Даже похожий на число ID остаётся строкой, включая начальные нули.
    assert get_type_hints(db2.get_game)["poll_id"] is str
    db2.create_game(
        test_db,
        poll_id="0012",
        kind="monthly_subscription",
        status="open",
        poll_template_id=None,
        poll_name_snapshot="Абонемент",
        question_snapshot="Играем?",
        chat_id=-101,
        poll_message_id=7,
        opened_at="2026-02-01T12:00:00+00:00",
    ).unwrap()
    game = db2.get_game(test_db, "0012").unwrap()
    assert game["poll_id"] == "0012"
    assert db2.get_open_monthly_game(test_db) == Success(game)
    # Без снимка целевого месяца нельзя считать абонемент февральским
    # только потому, что голосование открыли в феврале.
    assert db2.get_monthly_game_by_target_month(test_db, "2026-02") == Success(None)
    assert db2.get_game(test_db, "12") == Failure(NotFound("game", "12"))

    # В нетипизированном JSON может прийти число вместо строки. Это ошибка
    # входных данных, а не отсутствие игры с приведённым к строке ID.
    numeric_id = json.loads("12")
    error = db2.get_game(test_db, numeric_id).failure()
    assert isinstance(error, InvalidData) and error.field == "poll_id"

    # Некорректную цену отклоняет сама таблица при записи. Оба способа
    # чтения должны видеть первоначальный снимок, а не исправленную цену.
    with pytest.raises(sqlite3.IntegrityError, match=r"games\.cost_snapshot"):
        test_db.conn.execute("UPDATE games SET cost_snapshot = 'неизвестно'")
    assert db2.get_game(test_db, "0012") == Success(game)
    assert db2.get_open_games(test_db) == Success([game])


def test_game_search_rejects_invalid_dates_and_hall_ids(test_db: db2.DB) -> None:
    # Формально пустой результат по неверному ключу позволил бы открыть
    # повторный опрос или отменить игру без учёта уже сделанных списаний.
    for result, field in (
        (db2.get_regular_games_for_date(test_db, "2026-02-29"), "game_date"),
        (db2.get_regular_games_for_date(test_db, "20260201"), "game_date"),
        (db2.get_regular_games_for_date(test_db, "2026-02-01", True), "hall_id"),
        (db2.get_monthly_game_by_target_month(test_db, "2026-2"), "target_month"),
        (db2.get_monthly_game_by_target_month(test_db, "2026-13"), "target_month"),
    ):
        error = result.failure()
        assert isinstance(error, InvalidData) and error.field == field


def test_storage_failure_is_not_an_empty_search(test_db: db2.DB) -> None:
    # Иначе после ошибки запроса бот мог бы открыть второй месячный опрос.
    test_db.conn.execute("ALTER TABLE games RENAME TO unavailable_games")
    error = db2.get_open_monthly_game(test_db).failure()
    assert isinstance(error, StorageFailure)
    assert error.operation == "get_open_monthly_game"
    assert error.sqlite_name == "SQLITE_ERROR"
    assert isinstance(db2.get_game(test_db, "12").failure(), StorageFailure)
    regular = db2.get_regular_games_for_date(test_db, "2026-02-01").failure()
    assert isinstance(regular, StorageFailure)
    assert regular.operation == "get_regular_games_for_date"
    monthly = db2.get_monthly_game_by_target_month(test_db, "2026-02").failure()
    assert isinstance(monthly, StorageFailure)
    assert monthly.operation == "get_monthly_game_by_target_month"


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("INSERT INTO players(id) VALUES (1), (1)", ConstraintKind.PRIMARY_KEY),
        ("INSERT INTO poll_templates(name) VALUES ('Зал')", ConstraintKind.NOT_NULL),
        # STRICT отклоняет неверный тип до расчёта платежа. Даже BLOB с
        # цифрами не должен становиться текстовым остатком кассы.
        (
            "INSERT INTO players(id, balance) VALUES (42, 'нет данных')",
            ConstraintKind.DATATYPE,
        ),
        ("INSERT INTO players(id, balance) VALUES (42, 12.5)", ConstraintKind.DATATYPE),
        (
            "UPDATE kv_store SET value = X'313233' WHERE key = 'fund_balance'",
            ConstraintKind.DATATYPE,
        ),
    ],
)
def test_constraint_kind_comes_from_sqlite(
    test_db: db2.DB, sql: str, kind: ConstraintKind
) -> None:
    # Все нарушения дают IntegrityError. Различаем их по коду SQLite,
    # не полагаясь на формулировку сообщения.
    with pytest.raises(sqlite3.IntegrityError) as caught:
        test_db.conn.execute(sql)
    error = db2.map_sqlite_error(caught.value, operation="write")
    assert error == ConstraintViolation(kind, "write", str(caught.value))


def test_integrity_error_without_code_is_not_a_conflict() -> None:
    # Даже знакомого текста недостаточно: без кода SQLite нельзя утверждать,
    # что повтор операции безопасен или что запись уже существует.
    error = sqlite3.IntegrityError("UNIQUE constraint failed: poll_templates.name")
    assert db2.map_sqlite_error(error, operation="insert") == StorageFailure(
        "insert", None, None, str(error)
    )


def test_balance_and_profile_are_different_contracts(test_db: db2.DB) -> None:
    # Нет игрока, нет игр и нулевой баланс — три разных утверждения.
    missing = Failure(NotFound("player", 42))
    assert db2.get_player_balance(test_db, 42) == missing
    assert db2.get_player_info(test_db, 42) == missing
    assert db2.get_player_stats(test_db, 42) == missing
    assert db2.update_player_balance(test_db, 42, 300) == missing
    assert db2.find_player_by_name(test_db, "Алиса") == Success([])

    db2.ensure_player(test_db, 42, fullname="Алиса").unwrap()
    assert db2.get_player_balance(test_db, 42) == Success(0)
    assert db2.get_player_stats(test_db, 42).unwrap()["games_total"] == 0
    db2.update_player_balance(test_db, 42, -150).unwrap()
    assert db2.get_player_balance(test_db, 42) == Success(-150)
    profile = db2.get_player_info(test_db, 42).unwrap()
    assert (profile["fullname"], profile["balance"]) == ("Алиса", -150)


def test_template_errors_are_not_all_name_conflicts(test_db: db2.DB) -> None:
    template: PollTemplateInput = {"name": "Пятница", "message": "Игра"}
    missing_id = db2.save_poll_template(test_db, template, match_by="id").failure()
    assert isinstance(missing_id, InvalidData) and missing_id.field == "id"
    hall = db2.save_poll_template(test_db, template).unwrap()

    # Одновременно меняем имя и задаём невозможный час. Занятого имени нет:
    # SQLite отказал именно из-за CHECK, старый шаблон должен остаться целым.
    error = db2.save_poll_template(
        test_db,
        {"id": hall, "name": "Среда", "message": "Игра", "open_hour_utc": 24},
        match_by="id",
    ).failure()
    assert isinstance(error, ConstraintViolation)
    assert error.kind == ConstraintKind.CHECK
    assert db2.get_poll_templates(test_db).unwrap()[0]["name"] == "Пятница"


def test_only_a_repeated_hall_month_is_a_payment_conflict(test_db: db2.DB) -> None:
    db2.insert_player(test_db, 101).unwrap()
    db2.insert_player(test_db, 202).unwrap()
    hall = db2.save_poll_template(test_db, {"name": "Зал", "message": "Игра"}).unwrap()

    def pay(payer: int, hall_id: int, amount: int):
        return db2.record_hall_payment_atomic(
            test_db, payer, hall_id, "2026-02", amount, "Зал"
        )

    # Отрицательный расход и ссылка на несуществующий зал не означают,
    # что месяц уже оплачен. Законная оплата после двух отказов проходит.
    for result, kind in (
        (pay(101, hall, -1), ConstraintKind.CHECK),
        (pay(101, 999, 500), ConstraintKind.FOREIGN_KEY),
    ):
        error = result.failure()
        assert isinstance(error, ConstraintViolation) and error.kind == kind
    assert pay(101, hall, 500) == Success(None)
    # В БД месяц — часть текстового ключа. Иначе «2026-2» и «2026-02»
    # позволили бы дважды списать деньги за один и тот же февраль.
    for invalid in (
        db2.get_unpaid_halls(test_db, "2026-2"),
        db2.record_hall_payment(test_db, hall, "2026-2", 500),
        db2.record_hall_payment_atomic(test_db, 202, hall, "2026-2", 500, "Зал"),
    ):
        assert isinstance(invalid, Failure)
        assert isinstance(invalid.failure(), InvalidData)
    assert pay(202, hall, 500) == Failure(
        AlreadyExists("hall_payment", (hall, "2026-02"))
    )
    assert db2.get_fund_balance(test_db) == Success(-500)
    assert test_db.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


@pytest.mark.parametrize("month", ["март", "2026-3", "2026-13"])
def test_invalid_month_does_not_remove_the_report_filter(
    test_db: db2.DB, month: str
) -> None:
    # Ошибочный фильтр никогда не должен расширять период отчёта до всей истории.
    for result in (
        db2.get_stats_summary(test_db, month),
        db2.get_poll_stats(test_db, 1, month),
        db2.get_player_stats(test_db, 42, month),
        db2.get_single_game_income_stats(test_db, before_month=month),
    ):
        assert isinstance(result.failure(), InvalidData)
