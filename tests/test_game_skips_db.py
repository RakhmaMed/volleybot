from pathlib import Path

import pytest

from src import db
from src.db_schema import prepare_database


def test_game_skips_persist_without_duplicates_and_sort_by_date_and_hall():
    assert db.get_game_skips() == []
    first = db.save_poll_template({"name": "Зал 1", "message": "Играем?"})
    second = db.save_poll_template({"name": "Зал 2", "message": "Играем?"})

    assert db.add_game_skip("2027-01-01", first) is True
    assert db.add_game_skip("2026-12-31", second) is True
    assert db.add_game_skip("2026-12-31", first) is True
    assert db.add_game_skip("2026-12-31") is True
    assert db.add_game_skip("2026-12-31", None) is False
    assert db.add_game_skip("2026-12-31", first) is False

    db.init_db()
    assert db.get_game_skips() == [
        ("2026-12-31", None),
        ("2026-12-31", first),
        ("2026-12-31", second),
        ("2027-01-01", first),
    ]


def test_remove_game_skip_for_one_hall_or_entire_date():
    first = db.save_poll_template({"name": "Зал 1", "message": "Играем?"})
    second = db.save_poll_template({"name": "Зал 2", "message": "Играем?"})
    db.add_game_skip("2027-01-01")
    db.add_game_skip("2027-01-01", first)
    db.add_game_skip("2027-01-01", second)
    db.add_game_skip("2027-01-02", first)

    assert db.remove_game_skip("2027-01-01", first) is True
    assert db.remove_game_skip("2027-01-01", first) is False
    assert db.get_game_skips() == [
        ("2027-01-01", None),
        ("2027-01-01", second),
        ("2027-01-02", first),
    ]
    assert db.remove_game_skip("2027-01-01") is True
    assert db.remove_game_skip("2027-01-01") is False
    assert db.get_game_skips() == [("2027-01-02", first)]
    assert db.remove_game_skip("2027-01-02", None) is True
    assert db.get_game_skips() == []


def test_deleting_hall_removes_only_its_skips():
    first = db.save_poll_template({"name": "Зал 1", "message": "Играем?"})
    second = db.save_poll_template({"name": "Зал 2", "message": "Играем?"})
    db.add_game_skip("2027-01-01", first)
    db.add_game_skip("2027-01-01", second)
    db.add_game_skip("2027-01-02")
    db.add_game_skip("2027-01-02", first)

    with db._connect() as conn:
        conn.execute("DELETE FROM poll_templates WHERE id = ?", (first,))
        conn.commit()

    assert db.get_game_skips() == [("2027-01-01", second), ("2027-01-02", None)]


@pytest.mark.parametrize("baseline_version", [9])
def test_prepare_adds_game_skips_without_losing_halls(
    baseline_db: Path, monkeypatch: pytest.MonkeyPatch
):
    # Берём настоящую структуру v9: в ней ещё нет ни исключений, ни их индекса.
    prepared = baseline_db.with_name("prepared.db")
    prepare_database(baseline_db, prepared)
    monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(prepared))
    assert db.get_game_skips() == []
    assert [hall["id"] for hall in db.get_poll_templates()] == [1, 2, 3]
    assert db.add_game_skip("2027-01-01", 1) is True
    assert db.add_game_skip("2027-01-01") is True
    assert db.add_game_skip("2027-01-01") is False
