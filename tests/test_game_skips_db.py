from contextlib import closing
from pathlib import Path

import pytest
from returns.result import Failure, Success

from src import db2
from src.db_schema import prepare_database
from src.types import (
    AlreadyExists,
    GameSkips,
    InvalidData,
    NotFound,
    PollTemplateId,
    StorageFailure,
)


def _create_halls(db: db2.DB) -> tuple[PollTemplateId, PollTemplateId]:
    first = db2.save_poll_template(db, {"name": "Зал 1", "message": "Играем?"}).unwrap()
    second = db2.save_poll_template(
        db, {"name": "Зал 2", "message": "Играем?"}
    ).unwrap()
    return first, second


def test_game_skips_persist_without_duplicates_and_sort_by_date_and_hall(
    test_db: db2.DB,
) -> None:
    assert db2.get_game_skips(test_db) == Success([])
    first, second = _create_halls(test_db)
    day = "2026-12-31"

    # Записываем в обратном порядке. Общая отмена не заменяет ранее добавленные
    # залы, а повтор каждого вида должна остановить своя проверка уникальности.
    assert db2.add_game_skip(test_db, "2027-01-01", first) == Success(None)
    assert db2.add_game_skip(test_db, day, second) == Success(None)
    assert db2.add_game_skip(test_db, day, first) == Success(None)
    assert db2.add_game_skip(test_db, day) == Success(None)
    for hall_id in (None, first):
        assert db2.add_game_skip(test_db, day, hall_id) == Failure(
            AlreadyExists("game_skip", (day, hall_id))
        )

    # Проверка с другого соединения заметит незавершённую запись. Планировщик
    # ищет именно кортежи, поэтому строки sqlite3.Row здесь тоже не подойдут.
    with closing(db2.DB(test_db.path)) as reopened:
        assert db2.get_game_skips(reopened) == Success(
            [(day, None), (day, first), (day, second), ("2027-01-01", first)]
        )


def test_remove_game_skip_for_one_hall_or_entire_date(test_db: db2.DB) -> None:
    first, second = _create_halls(test_db)
    day = "2027-01-01"
    db2.add_game_skip(test_db, day).unwrap()
    db2.add_game_skip(test_db, day, first).unwrap()
    db2.add_game_skip(test_db, day, second).unwrap()
    db2.add_game_skip(test_db, "2027-01-02", first).unwrap()

    # Наличие общей отмены не даёт снять отмену за первый зал дважды.
    # Второй зал и соседняя дата не должны зависеть от точечного удаления.
    assert db2.remove_game_skip(test_db, day, first) == Success(None)
    assert db2.remove_game_skip(test_db, day, first) == Failure(
        NotFound("game_skip", (day, first))
    )
    assert db2.get_game_skips(test_db) == Success(
        [(day, None), (day, second), ("2027-01-02", first)]
    )

    # Без ID снимаются все отмены за день, даже когда общей записи нет.
    assert db2.remove_game_skip(test_db, day) == Success(None)
    assert db2.remove_game_skip(test_db, day) == Failure(
        NotFound("game_skip", (day, None))
    )
    assert db2.get_game_skips(test_db) == Success([("2027-01-02", first)])
    assert db2.remove_game_skip(test_db, "2027-01-02", None) == Success(None)
    assert db2.get_game_skips(test_db) == Success([])


def test_deleting_hall_removes_only_its_skips(test_db: db2.DB) -> None:
    first, second = _create_halls(test_db)
    db2.add_game_skip(test_db, "2027-01-01", first).unwrap()
    db2.add_game_skip(test_db, "2027-01-01", second).unwrap()
    db2.add_game_skip(test_db, "2027-01-02").unwrap()
    db2.add_game_skip(test_db, "2027-01-02", first).unwrap()

    # Каскад удаляет обе ссылки на первый зал, но не отмены за те же даты
    # с другим ID или с NULL. Так проверяем и включение внешних ключей.
    test_db.conn.execute("DELETE FROM poll_templates WHERE id = ?", (first,))
    assert db2.get_game_skips(test_db) == Success(
        [("2027-01-01", second), ("2027-01-02", None)]
    )


def test_prepare_preserves_halls_and_game_skips(
    baseline_db: Path, baseline_version: int
) -> None:
    # В v9 таблицы ещё нет, в v10 уже есть общая отмена и отмена для зала 3.
    # После подготовки на обеих схемах должен работать индекс общих отмен.
    expected: GameSkips = (
        [] if baseline_version == 9 else [("2025-01-03", None), ("2025-01-10", 3)]
    )
    prepared = baseline_db.with_name("prepared.db")
    prepare_database(baseline_db, prepared)
    with closing(db2.DB(prepared)) as ready:
        assert db2.get_game_skips(ready) == Success(expected)
        assert [hall["id"] for hall in db2.get_poll_templates(ready).unwrap()] == [
            1,
            2,
            3,
        ]
        assert db2.add_game_skip(ready, "2027-01-01", 1) == Success(None)
        assert db2.add_game_skip(ready, "2027-01-01") == Success(None)
        assert db2.add_game_skip(ready, "2027-01-01") == Failure(
            AlreadyExists("game_skip", ("2027-01-01", None))
        )


def test_missing_hall_does_not_create_or_remove_a_global_skip(test_db: db2.DB) -> None:
    # ID 0 не существует, но это не None. Проверка по истинности вместо
    # проверки на None распространила бы команду на все залы.
    day = "2027-01-01"
    assert db2.add_game_skip(test_db, day, 0) == Failure(NotFound("hall", 0))
    db2.add_game_skip(test_db, day).unwrap()
    assert db2.remove_game_skip(test_db, day, 0) == Failure(
        NotFound("game_skip", (day, 0))
    )
    assert db2.get_game_skips(test_db) == Success([(day, None)])


def test_bool_cannot_select_a_hall_or_all_halls(test_db: db2.DB) -> None:
    # SQLite связывает True как 1. Если пропустить проверку типа, можно
    # незаметно удалить отмену первого зала, а False принять за все залы.
    first, _ = _create_halls(test_db)
    day = "2027-01-01"
    assert first == 1
    db2.add_game_skip(test_db, day, first).unwrap()
    for hall_id in (True, False):
        for operation in (db2.add_game_skip, db2.remove_game_skip):
            error = operation(test_db, day, hall_id).failure()
            assert isinstance(error, InvalidData) and error.field == "hall_id"
    assert db2.get_game_skips(test_db) == Success([(day, first)])


@pytest.mark.parametrize("invalid_day", ["2027-02-29", "20270101"])
def test_invalid_date_stops_writes_and_reading_the_schedule(
    test_db: db2.DB, invalid_day: str
) -> None:
    # Несуществующий день и дата без разделителей одинаково опасны для
    # поиска по строке. Не исправляем их молча и не отдаём неполный список.
    db2.add_game_skip(test_db, "2026-12-31").unwrap()
    for operation in (db2.add_game_skip, db2.remove_game_skip):
        error = operation(test_db, invalid_day).failure()
        assert isinstance(error, InvalidData) and error.field == "game_date"
    assert db2.get_game_skips(test_db) == Success([("2026-12-31", None)])
    test_db.conn.execute(
        "INSERT INTO game_skips (game_date) VALUES (?)", (invalid_day,)
    )
    error = db2.get_game_skips(test_db).failure()
    assert isinstance(error, InvalidData) and error.field == "game_date"


def test_failed_insert_rolls_back_instead_of_reporting_a_duplicate(
    test_db: db2.DB,
) -> None:
    # RAISE(FAIL) срабатывает после вставки и сам её не отменяет. Отказ
    # триггера не означает ни повтор, ни отсутствие зала.
    test_db.conn.execute("""
        CREATE TRIGGER fail_skip AFTER INSERT ON game_skips
        BEGIN SELECT RAISE(FAIL, 'Ошибка записи'); END
    """)
    error = db2.add_game_skip(test_db, "2027-01-01").failure()
    assert isinstance(error, StorageFailure) and error.operation == "add_game_skip"
    assert not test_db.conn.in_transaction
    assert db2.get_game_skips(test_db) == Success([])


def test_unavailable_table_is_not_an_empty_schedule_or_missing_skip(
    test_db: db2.DB,
) -> None:
    # Без таблицы нельзя ни возобновлять все игры, ни сообщать администратору,
    # что запрошенной отмены нет. Проверяем сбой уже после открытия БД.
    test_db.conn.execute("DROP TABLE game_skips")
    read_error = db2.get_game_skips(test_db).failure()
    assert (
        isinstance(read_error, StorageFailure)
        and read_error.operation == "get_game_skips"
    )
    remove_error = db2.remove_game_skip(test_db, "2027-01-01").failure()
    assert (
        isinstance(remove_error, StorageFailure)
        and remove_error.operation == "remove_game_skip"
    )
    assert not test_db.conn.in_transaction
