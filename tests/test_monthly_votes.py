"""Расчёт абонементов требует полного и актуального набора голосов."""

from unittest.mock import MagicMock, patch

import pytest
from returns.result import Failure, Success

from src import db, db2
from src.services.poll_service import PollService, calculate_subscription
from src.types import InvalidData, JsonValue, MonthlyVotes, StorageFailure

POLL_ID = "monthly"
# Индекс 1 ведёт к просмотру результата (None), а [] означает отзыв голоса.
VOTES: MonthlyVotes = {101: [0], 202: [0], 303: [1], 404: []}


@pytest.fixture
def monthly_db(test_db: db2.DB) -> db2.DB:
    db2.create_game(
        test_db,
        poll_id=POLL_ID,
        kind="monthly_subscription",
        status="open",
        poll_template_id=None,
        poll_name_snapshot="monthly_subscription",
        question_snapshot="Абонемент?",
        chat_id=1,
        poll_message_id=10,
        opened_at="2026-03-20T10:00:00+00:00",
        target_month_snapshot="2026-04",
        options=["Зал", "Смотреть результат"],
        option_poll_names=["Зал", None],
    ).unwrap()
    for player_id, options in VOTES.items():
        db2.insert_player(test_db, player_id).unwrap()
        db2.save_monthly_vote(test_db, POLL_ID, player_id, options).unwrap()
    return test_db


def _corrupt_vote(database: db2.DB, raw: str) -> None:
    # Обходим проверку при записи, сохраняя остальные голоса корректными.
    cursor = database.conn.execute(
        "UPDATE monthly_poll_votes SET option_ids_json = ? "
        "WHERE game_poll_id = ? AND player_id = 202",
        (raw, POLL_ID),
    )
    assert cursor.rowcount == 1


def test_load_monthly_votes(monthly_db: db2.DB) -> None:
    assert db2.load_monthly_votes(monthly_db, POLL_ID) == Success(VOTES)
    assert db.load_monthly_votes(POLL_ID) == VOTES

    monthly_db.conn.execute("DELETE FROM monthly_poll_votes")
    assert db2.load_monthly_votes(monthly_db, POLL_ID) == Success({})


@pytest.mark.parametrize(
    "raw", ["[", "0", '[0, "1"]', "[1.0]", "[null]", "[true]", "[-1]"]
)
def test_one_bad_vote_invalidates_all_votes(monthly_db: db2.DB, raw: str) -> None:
    _corrupt_vote(monthly_db, raw)

    result = db2.load_monthly_votes(monthly_db, POLL_ID)
    assert isinstance(result, Failure)
    error = result.failure()
    assert isinstance(error, InvalidData)
    assert error.field == "monthly_poll_votes.option_ids_json"
    assert "202" in error.detail
    with pytest.raises(ValueError):
        db.load_monthly_votes(POLL_ID)


def test_bool_does_not_overwrite_vote(monthly_db: db2.DB) -> None:
    # В Python True равен 1, но это не индекс варианта Telegram.
    error = db2.save_monthly_vote(monthly_db, POLL_ID, 202, [True]).failure()
    assert isinstance(error, InvalidData)
    assert db2.load_monthly_votes(monthly_db, POLL_ID) == Success(VOTES)


@pytest.mark.parametrize(
    ("raw_index", "expected"),
    [(0, {101: [0]}), (True, None), (False, None), ("0", None), (0.0, None)],
)
def test_restore_does_not_coerce_cached_votes(
    monthly_db: db2.DB, raw_index: JsonValue, expected: MonthlyVotes | None
) -> None:
    # Старые опросы могли хранить ответы только в poll_state. Ключи JSON
    # действительно строковые, но сам выбор должен оставаться целым числом.
    # False и 0.0 равны 0 в Python: их приведение молча оформило бы подписку.
    monthly_db.conn.execute("DELETE FROM monthly_poll_votes")
    db.save_state(db.POLL_STATE_KEY, {POLL_ID: {"monthly_votes": {"101": [raw_index]}}})
    service = PollService()
    service.load_persisted_state()
    restored = service.get_poll_data(POLL_ID)
    assert (restored.monthly_votes if restored else None) == expected


def test_restore_does_not_hide_a_bad_vote_behind_the_cache(monthly_db: db2.DB) -> None:
    # Копия в poll_state корректна, но может быть старше последнего ответа.
    # Нельзя восстановить по ней опрос, если основная таблица повреждена.
    db.save_state(db.POLL_STATE_KEY, {POLL_ID: {"monthly_votes": VOTES}})
    _corrupt_vote(monthly_db, "[true]")
    service = PollService()
    service.load_persisted_state()
    assert service.get_poll_data(POLL_ID) is None


@pytest.fixture
def service(monthly_db: db2.DB, mock_bot: MagicMock) -> PollService:
    # Для расчёта абонемента нужна платная аренда, одной цены для игрока мало.
    # Прежний подписчик отличается от новых: заметим и замену, и очистку списка.
    db2.save_poll_template(
        monthly_db,
        {
            "name": "Зал",
            "message": "Игра?",
            "cost": 150,
            "cost_per_game": 1500,
            "game_day": "fri",
            "subs": [303],
        },
    ).unwrap()
    mock_bot.send_message.return_value.message_id = 11
    service = PollService()
    service.load_persisted_state()
    return service


async def test_close_skips_withdrawn_votes_and_viewers(
    monthly_db: db2.DB, service: PollService, mock_bot: MagicMock
) -> None:
    # Игрок отозвал голос после загрузки опроса: старый выбор уже не оплачивается.
    db2.save_monthly_vote(monthly_db, POLL_ID, 202, []).unwrap()
    assert await service.close_poll(mock_bot, POLL_ID) is True

    assert db.get_poll_templates()[0].get("subs") == [101]
    charges = monthly_db.conn.execute("SELECT player_id FROM transactions")
    assert [row[0] for row in charges] == [101]


@pytest.mark.parametrize("raw", ["[true]", "[2]", pytest.param(None, id="sqlite")])
async def test_close_stops_when_votes_are_unreliable(
    monthly_db: db2.DB, service: PollService, mock_bot: MagicMock, raw: str | None
) -> None:
    conn = monthly_db.conn
    conn.execute("UPDATE players SET balance = 1000")
    db.update_fund_balance(500)
    cached = service.get_poll_data(POLL_ID)
    assert cached is not None and cached.monthly_votes == VOTES
    service.persist_state()

    # Ломаем только повторное чтение. Ни кэш, ни уцелевшие голоса не годятся для расчёта.
    if raw is None:
        conn.execute("ALTER TABLE monthly_poll_votes RENAME TO unavailable_votes")
        error = db2.load_monthly_votes(monthly_db, POLL_ID).failure()
        assert isinstance(error, StorageFailure)
    else:
        _corrupt_vote(monthly_db, raw)

    with patch(
        "src.services.poll_service.calculate_subscription", wraps=calculate_subscription
    ) as calculate:
        assert await service.close_poll(mock_bot, POLL_ID) is False

    calculate.assert_not_called()
    assert db.get_poll_templates()[0].get("subs") == [303]
    assert dict(conn.execute("SELECT id, balance FROM players")) == dict.fromkeys(
        VOTES, 1000
    )
    assert db.get_fund_balance() == 500
    assert conn.execute("SELECT 1 FROM transactions").fetchone() is None
    game = db.get_game(POLL_ID)
    assert game is not None and game["status"] == "open" and game["closed_at"] is None
    assert service.get_poll_data(POLL_ID) is cached
    assert cached.status == "open" and cached.monthly_votes == VOTES
    assert POLL_ID in db.load_state(db.POLL_STATE_KEY)
