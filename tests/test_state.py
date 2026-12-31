"""Состояние сервисов на временной БД, без обработчиков и сети."""

from contextlib import closing
from unittest.mock import MagicMock, patch

import pytest
from returns.result import Failure, Success

from src import db2
from src.poll import PollData, VoterInfo
from src.services import BotStateService, PollService
from src.services.state import StateError
from src.types import (
    DBResult,
    InvalidData,
    InvariantViolation,
    PollTemplate,
    StorageFailure,
)


def test_first_start_does_not_write_defaults_until_save(test_db: db2.DB) -> None:
    # При первом запуске в kv_store есть только касса. Отсутствие обоих ключей
    # допустимо, но одно лишь чтение не должно записывать пустой снимок.
    bot = BotStateService(test_db, default_chat_id=-101)
    polls = PollService(test_db)
    polls.load_persisted_state()
    assert bot.is_enabled() is True and bot.get_chat_id() == -101
    assert polls.get_all_polls() == {}
    assert db2.load_state(test_db, db2.BOT_STATE_KEY) == Success(None)
    assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(None)
    bot.persist_state()
    polls.persist_state()
    assert db2.load_state(test_db, db2.BOT_STATE_KEY) == Success(
        {"bot_enabled": True, "chat_id": -101}
    )
    assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success({})


def test_configured_chat_replaces_stored_chat_without_enabling_bot(
    test_db: db2.DB,
) -> None:
    # После /stop группу могли перенести в другой чат. Сохраняем новый ID,
    # но запустить рассылку может только команда администратора, не перезапуск.
    bot = BotStateService(test_db, default_chat_id=-101)
    bot.set_enabled(False)
    bot.set_chat_id(-202)
    assert bot.get_chat_id() == -202
    assert db2.load_state(test_db, db2.BOT_STATE_KEY) == Success(
        {"bot_enabled": False, "chat_id": -202}
    )
    restored = BotStateService(test_db, default_chat_id=-303)
    assert restored.is_enabled() is False and restored.get_chat_id() == -303
    assert db2.load_state(test_db, db2.BOT_STATE_KEY) == Success(
        {"bot_enabled": False, "chat_id": -303}
    )
    # Если конфигурация совпала, повторный запуск не требует права записи.
    test_db.conn.execute("PRAGMA query_only = ON")
    assert BotStateService(test_db, default_chat_id=-303).is_enabled() is False


@pytest.mark.parametrize(
    "raw",
    [
        "{",
        "null",
        "[]",
        "{}",
        '{"chat_id": -1}',
        '{"bot_enabled": false}',
        '{"bot_enabled": "false", "chat_id": -1}',
        '{"bot_enabled": 0, "chat_id": -1}',
        '{"bot_enabled": false, "chat_id": "-1"}',
        '{"bot_enabled": false, "chat_id": true}',
    ],
)
def test_bad_bot_state_is_not_a_first_start(test_db: db2.DB, raw: str) -> None:
    # Строка false истинна в Python, а bool является подклассом int. Приведение
    # типов могло включить бота или затереть повреждение новым ID из конфига.
    test_db.conn.execute(
        "INSERT INTO kv_store(key, value) VALUES ('bot_state', ?)", (raw,)
    )
    with pytest.raises(StateError, match="bot_state") as error:
        BotStateService(test_db, default_chat_id=-101)
    assert isinstance(error.value.error, InvalidData)
    assert (
        test_db.conn.execute(
            "SELECT value FROM kv_store WHERE key='bot_state'"
        ).fetchone()[0]
        == raw
    )


def test_unreadable_state_is_not_a_first_start(test_db: db2.DB) -> None:
    # БД была исправна при открытии. Ошибка SELECT не должна превращаться
    # ни во включение бота, ни в отсутствие активных голосований.
    test_db.conn.execute("ALTER TABLE kv_store RENAME TO unavailable")
    with pytest.raises(StateError, match="bot_state") as bot_error:
        BotStateService(test_db, default_chat_id=-101)
    assert isinstance(bot_error.value.error, StorageFailure)
    with pytest.raises(StateError, match="poll_state") as poll_error:
        PollService(test_db).load_persisted_state()
    assert isinstance(poll_error.value.error, StorageFailure)
    assert not test_db.conn.in_transaction


def test_write_failure_does_not_publish_uncommitted_changes(test_db: db2.DB) -> None:
    bot = BotStateService(test_db, default_chat_id=-101)
    bot.set_enabled(False)
    polls = PollService(test_db)
    polls._poll_data["old"] = PollData(chat_id=-101, poll_msg_id=2)
    polls.persist_state()
    previous = db2.load_state(test_db, db2.POLL_STATE_KEY).unwrap()
    polls.delete_poll("old")
    # Чтение работает, но SQLite отклоняет запись. То же должно происходить
    # при автоматической смене чата в конструкторе и при финальном сохранении.
    test_db.conn.execute("PRAGMA query_only = ON")
    for write in (
        lambda: bot.set_enabled(True),
        lambda: bot.set_chat_id(-202),
        lambda: BotStateService(test_db, default_chat_id=-202),
        bot.persist_state,
        polls.persist_state,
    ):
        with pytest.raises(StateError) as error:
            write()
        assert isinstance(error.value.error, StorageFailure)
        assert not test_db.conn.in_transaction
    assert bot.is_enabled() is False and bot.get_chat_id() == -101
    assert db2.load_state(test_db, db2.BOT_STATE_KEY) == Success(
        {"bot_enabled": False, "chat_id": -101}
    )
    assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(previous)


def test_persist_poll_state_roundtrip(test_db: db2.DB) -> None:
    # Старый опрос существует только в poll_state. Задача привязана к event
    # loop первого процесса и не должна попадать в данные для нового процесса.
    service = PollService(test_db)
    service._poll_data["poll123"] = PollData(
        chat_id=1,
        poll_msg_id=2,
        info_msg_id=3,
        yes_voters=[VoterInfo(id=7, name="@user7", update_id=1)],
        last_message_text="cached",
        subs=[7],
    )
    service._update_tasks["poll123"] = MagicMock()
    service.persist_state()
    stored = db2.load_state(test_db, db2.POLL_STATE_KEY).unwrap()
    assert isinstance(stored, dict) and "poll123" in stored
    assert "update_task" not in stored["poll123"]

    restarted = PollService(test_db)
    restarted.load_persisted_state()
    assert restarted.has_poll("poll123")
    restored = restarted.get_poll_data("poll123")
    assert restored is not None
    assert (restored.chat_id, restored.poll_msg_id, restored.info_msg_id) == (1, 2, 3)
    assert restored.last_message_text == "cached" and restored.subs == [7]
    assert [(v.id, v.name, v.update_id) for v in restored.yes_voters] == [
        (7, "@user7", 1)
    ]
    assert restarted._update_tasks == {"poll123": None}


def _game(
    db: db2.DB, poll_id: str, status: str = "open", hall: int | None = None
) -> None:
    db2.create_game(
        db,
        poll_id=poll_id,
        status=status,
        kind="regular",
        poll_template_id=hall,
        poll_name_snapshot="Пятница",
        question_snapshot="Играем?",
        chat_id=1,
        poll_message_id=2,
        info_message_id=3,
        opened_at="2026-04-02T16:00:00+00:00",
        options=["Да", "Нет"],
        last_info_text="Из игры",
    ).unwrap()


def test_load_persisted_state_prefers_db_subs_for_regular_games(
    test_db: db2.DB,
) -> None:
    db2.ensure_player(test_db, 10, "old_sub").unwrap()
    db2.ensure_player(test_db, 20, "fresh_sub").unwrap()
    hall = db2.save_poll_template(
        test_db,
        {"name": "Пятница", "message": "Играем?", "game_day": "fri", "subs": [20]},
    ).unwrap()
    _game(test_db, "poll123", hall=hall)
    # Перезапуск не должен вернуть отписавшегося игрока или чужой старый
    # опрос. При этом текст последнего обновления по-прежнему берём из кэша.
    db2.save_state(
        test_db,
        db2.POLL_STATE_KEY,
        {
            "poll123": {"subs": [10], "last_message_text": "cached", "chat_id": -999},
            "stale": {"chat_id": 1, "poll_msg_id": 33},
        },
    ).unwrap()
    service = PollService(test_db)
    service.load_persisted_state()
    assert list(service.get_all_polls()) == ["poll123"]
    restored = service.get_poll_data("poll123")
    assert restored is not None and restored.subs == [20]
    assert restored.chat_id == 1 and restored.last_message_text == "cached"
    assert restored.game_date == "2026-04-03" and restored.options == ["Да", "Нет"]


def test_load_persisted_state_fills_missing_voted_at_for_regular_games(
    test_db: db2.DB,
) -> None:
    _game(test_db, "poll123")
    # В старом голосе нет времени. Подставляем открытие, а не время перезапуска,
    # не меняем уже записанное время второго голоса и не сортируем по update_id.
    db2.save_state(
        test_db,
        db2.POLL_STATE_KEY,
        {
            "poll123": {
                "yes_voters": [
                    {"id": 10, "name": "@legacy", "update_id": 5},
                    {
                        "id": 20,
                        "name": "@new",
                        "update_id": 1,
                        "voted_at": "2026-04-02T19:45:00+00:00",
                    },
                ]
            }
        },
    ).unwrap()
    service = PollService(test_db)
    service.load_persisted_state()
    restored = service.get_poll_data("poll123")
    assert restored is not None and restored.last_message_text == "Из игры"
    assert [(v.id, v.voted_at) for v in restored.yes_voters] == [
        (10, "2026-04-02T16:00:00+00:00"),
        (20, "2026-04-02T19:45:00+00:00"),
    ]


def test_restore_reads_games_and_subscribers_from_one_snapshot(test_db: db2.DB) -> None:
    # В WAL второй процесс может отписать игрока между двумя SELECT. Первый
    # запуск должен видеть старый состав целиком, следующий уже увидит отписку.
    assert test_db.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db2.ensure_player(test_db, 20).unwrap()
    hall = db2.save_poll_template(
        test_db, {"name": "Пятница", "message": "Играем?", "subs": [20]}
    ).unwrap()
    _game(test_db, "regular", hall=hall)
    service = PollService(test_db)
    read_templates = db2.get_poll_templates
    with closing(db2.DB(test_db.path)) as writer:
        writer.conn.execute("PRAGMA busy_timeout=0")

        def unsubscribe_before_read(db: db2.DB) -> DBResult[list[PollTemplate]]:
            writer.conn.execute("DELETE FROM poll_subscriptions WHERE user_id = 20")
            return read_templates(db)

        with patch.object(db2, "get_poll_templates", unsubscribe_before_read):
            service.load_persisted_state()
    assert service.get_all_polls()["regular"].subs == [20]
    assert not test_db.conn.in_transaction
    service.load_persisted_state()
    assert service.get_all_polls()["regular"].subs == []


def test_only_missing_game_allows_cache_only_poll(test_db: db2.DB) -> None:
    # При отсутствии открытых игр старый кэш может содержать одновременно
    # настоящий старый опрос и остатки уже закрытых и отменённых игр.
    _game(test_db, "finished", "closed")
    _game(test_db, "skipped", "cancelled")
    db2.save_state(
        test_db,
        db2.POLL_STATE_KEY,
        {
            key: {"chat_id": 1, "poll_msg_id": 2}
            for key in ("legacy", "finished", "skipped")
        },
    ).unwrap()
    service = PollService(test_db)
    service.load_persisted_state()
    assert list(service.get_all_polls()) == ["legacy"]
    failure = StorageFailure("get_game", None, None, "недоступна games")
    with (
        patch.object(db2, "get_game", return_value=Failure(failure)),
        pytest.raises(StateError) as error,
    ):
        service.load_persisted_state()
    assert error.value.error == failure
    assert list(service.get_all_polls()) == ["legacy"]


@pytest.mark.parametrize(
    "raw", ["{", "null", "[]", '{"poll123": null}', '{"poll123": []}']
)
def test_bad_poll_cache_is_not_empty_even_with_open_game(
    test_db: db2.DB, raw: str
) -> None:
    # games содержит ID сообщения, но не индивидуальные обычные голоса.
    # Подстановка пустого кэша здесь выглядела бы как отзыв всех ответов.
    _game(test_db, "poll123")
    test_db.conn.execute(
        "INSERT INTO kv_store(key, value) VALUES ('poll_state', ?)", (raw,)
    )
    service = PollService(test_db)
    with pytest.raises(StateError, match="poll_state") as error:
        service.load_persisted_state()
    assert isinstance(error.value.error, InvalidData)
    assert service.get_all_polls() == {}
    assert not test_db.conn.in_transaction


@pytest.mark.parametrize(
    "bad_voter", [None, 42, {"id": True, "name": "Игрок"}, {"id": 10}]
)
def test_partial_restore_cannot_overwrite_cache_on_shutdown(
    test_db: db2.DB, bad_voter: object
) -> None:
    service = PollService(test_db)
    original = PollData(chat_id=1, poll_msg_id=2)
    pending = MagicMock()
    service._poll_data["old"] = original
    service._update_tasks["old"] = pending
    _game(test_db, "first")
    _game(test_db, "broken")
    # Ошибка после корректного опроса и корректного голоса. Нельзя опубликовать
    # даже частичный результат и затем перезаписать им повреждённые данные.
    cache = {"broken": {"yes_voters": [{"id": 7, "name": "@user7"}, bad_voter]}}
    db2.save_state(test_db, db2.POLL_STATE_KEY, cache).unwrap()
    with pytest.raises(StateError, match="broken.*yes_voters") as error:
        service.load_persisted_state()
    assert isinstance(error.value.error, InvalidData)
    assert service.get_all_polls() == {"old": original}
    assert service._update_tasks == {"old": pending}
    pending.cancel.assert_not_called()
    with pytest.raises(StateError) as blocked:
        service.persist_state()
    assert isinstance(blocked.value.error, InvariantViolation)
    assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(cache)
    # После отдельного исправления тот же сервис может загрузить снимок целиком.
    db2.save_state(test_db, db2.POLL_STATE_KEY, {}).unwrap()
    service.load_persisted_state()
    assert set(service.get_all_polls()) == {"first", "broken"}
    pending.cancel.assert_called_once_with()
    service.persist_state()


@pytest.mark.parametrize(
    "column,raw",
    [
        ("options_json", "["),
        ("options_json", "[true]"),
        ("option_poll_names_json", '"Зал"'),
        ("option_poll_names_json", "[1]"),
        ("opened_at", "вчера"),
        ("game_date", "2026-02-30"),
    ],
)
def test_bad_game_snapshot_aborts_restore(
    test_db: db2.DB, column: str, raw: str
) -> None:
    # Обходим запись DB API, чтобы проверить и повреждённый JSON, и корректный
    # JSON неверного типа. Преобразование элементов через str скрыло бы ошибку.
    _game(test_db, "bad-snapshot")
    test_db.conn.execute(f"UPDATE games SET {column} = ?", (raw,))
    service = PollService(test_db)
    with pytest.raises(StateError, match="bad-snapshot") as error:
        service.load_persisted_state()
    assert isinstance(error.value.error, InvalidData)
    assert service.get_all_polls() == {}


@pytest.mark.parametrize("table", ["games", "poll_subscriptions"])
def test_open_game_and_template_read_failures_are_not_empty_lists(
    test_db: db2.DB, table: str
) -> None:
    # Без таблицы подписок участники могли бы потерять приоритет. Сбой чтения
    # самих игр не должен активировать восстановление только из старого кэша.
    hall = db2.save_poll_template(test_db, {"name": "Зал", "message": "Игра"}).unwrap()
    _game(test_db, "regular", hall=hall)
    db2.save_state(
        test_db, db2.POLL_STATE_KEY, {"old": {"chat_id": 1, "poll_msg_id": 2}}
    ).unwrap()
    test_db.conn.execute(f"ALTER TABLE {table} RENAME TO unavailable")
    service = PollService(test_db)
    with pytest.raises(StateError) as error:
        service.load_persisted_state()
    assert isinstance(error.value.error, StorageFailure)
    assert not test_db.conn.in_transaction
    assert service.get_all_polls() == {}
