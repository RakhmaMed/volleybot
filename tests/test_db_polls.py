import sqlite3
from pathlib import Path

import pytest
from returns.iterables import Fold
from returns.pipeline import flow
from returns.pointfree import bind
from returns.result import Failure, Success

from src import db
from src.db2 import (
    DB,
    add_poll_subscription,
    close_game,
    create_game,
    get_open_game_by_template_id,
    get_open_monthly_game,
    get_player_stats,
    get_poll_stats,
    get_poll_templates,
    get_single_game_income_stats,
    get_stats_summary,
    insert_player,
    save_game_participants,
    save_monthly_vote,
    save_poll_template,
)
from src.db_schema import SCHEMA_VERSION, prepare_database
from src.types import (
    AlreadyExists,
    DBResult,
    GameParticipant,
    NotFound,
    PollTemplate,
    PollTemplateInput,
)


def _create_closed_game_with_participants(
    test_db: DB,
    *,
    poll_id: str,
    template_id: int,
    closed_at: str,
    cost_per_game_snapshot: int,
    participants: list[GameParticipant],
) -> DBResult[None]:
    return flow(
        Fold.collect(
            (
                insert_player(test_db, participant["player_id"])
                for participant in participants
            ),
            Success(()),
        ),
        bind(
            lambda _: create_game(
                test_db,
                poll_id=poll_id,
                kind="regular",
                status="closed",
                poll_template_id=template_id,
                poll_name_snapshot=f"Зал {template_id}",
                question_snapshot="Играем?",
                chat_id=1,
                poll_message_id=100,
                opened_at=closed_at,
                cost_per_game_snapshot=cost_per_game_snapshot,
            )
        ),
        bind(
            lambda _: close_game(
                test_db,
                poll_id,
                closed_at=closed_at,
                final_message_id=101,
            )
        ),
        bind(lambda _: save_game_participants(test_db, poll_id, participants)),
    )


class TestDBPolls:
    """Тесты для функций БД, связанных с шаблонами опросов."""

    def test_init_db_creates_poll_tables(self, test_db: DB) -> None:
        """Проверка инициализации таблиц для шаблонов опросов и подписок."""
        cursor = test_db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('poll_templates', 'poll_subscriptions', 'games', 'game_participants', 'monthly_poll_votes')"
        )
        tables = [row[0] for row in cursor.fetchall()]
        assert "poll_templates" in tables
        assert "poll_subscriptions" in tables
        assert "games" in tables
        assert "game_participants" in tables
        assert "monthly_poll_votes" in tables
        columns = {
            row[1] for row in test_db.conn.execute("PRAGMA table_info(poll_templates)")
        }
        assert "id" in columns
        assert "enabled" in columns
        sub_columns = {
            row[1] for row in test_db.conn.execute("PRAGMA table_info(poll_subscriptions)")
        }
        assert "poll_template_id" in sub_columns
        game_columns = {row[1] for row in test_db.conn.execute("PRAGMA table_info(games)")}
        assert "cost_per_game_snapshot" in game_columns
        player_columns = {
            row[1] for row in test_db.conn.execute("PRAGMA table_info(players)")
        }
        participant_columns = {
            row[1] for row in test_db.conn.execute("PRAGMA table_info(game_participants)")
        }
        assert "is_guest" in player_columns
        assert "is_guest" in participant_columns
        assert "guest_free_reason" in participant_columns

    def test_create_and_close_game(self, test_db: DB) -> None:
        save_poll_template(test_db, {"name": "Пятница", "message": "Игра"}).unwrap()
        template = get_poll_templates(test_db).unwrap()[0]

        create_game(
            test_db,
            poll_id="poll-1",
            kind="regular",
            status="open",
            poll_template_id=int(template["id"]),
            poll_name_snapshot="Пятница",
            question_snapshot="Играем?",
            chat_id=1,
            poll_message_id=10,
            info_message_id=11,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()
        game = get_open_game_by_template_id(test_db, int(template["id"])).unwrap()
        assert game is not None
        assert game["poll_id"] == "poll-1"
        assert game["info_message_id"] == 11

        close_game(
            test_db,
            "poll-1",
            closed_at="2026-03-01T12:00:00+00:00",
            final_message_id=12,
        ).unwrap()
        row = test_db.conn.execute(
            "SELECT status, final_message_id FROM games WHERE poll_id = 'poll-1'"
        ).fetchone()
        assert row["status"] == "closed"
        assert row["final_message_id"] == 12

    def test_prepare_adds_guest_columns_from_previous_schema(
        self, temp_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Старый игрок без гостевого флага остаётся обычным при явном переносе."""
        db.ensure_player(42)
        with db._connect() as conn:
            conn.execute("ALTER TABLE game_participants DROP COLUMN guest_free_reason")
            conn.execute("ALTER TABLE game_participants DROP COLUMN is_guest")
            conn.execute("ALTER TABLE players DROP COLUMN is_guest")
            conn.execute("PRAGMA user_version = 8")
            conn.execute("PRAGMA application_id = 0")
            conn.commit()

        with pytest.raises(sqlite3.DatabaseError, match="user_version=8"):
            db.init_db()
        prepared = temp_db.with_name("prepared.db")
        prepare_database(temp_db, prepared)
        monkeypatch.setenv("VOLLEYBOT_DB_PATH", str(prepared))
        db.init_db()

        with db._connect() as conn:
            player_columns = {row[1] for row in conn.execute("PRAGMA table_info(players)")}
            participant_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(game_participants)")
            }
            assert "is_guest" in player_columns
            assert {"is_guest", "guest_free_reason"} <= participant_columns
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert conn.execute("SELECT is_guest FROM players WHERE id = 42").fetchone() == (0,)

    def test_save_game_participants_persists_guest_fields(self, test_db: DB) -> None:
        save_poll_template(test_db, {"name": "Пятница", "message": "Игра"}).unwrap()
        insert_player(test_db, 123).unwrap()
        create_game(
            test_db,
            poll_id="regular-guest",
            kind="regular",
            status="open",
            poll_template_id=1,
            poll_name_snapshot="Пятница",
            question_snapshot="Играем?",
            chat_id=1,
            poll_message_id=1,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()
        save_game_participants(
            test_db,
            "regular-guest",
            [
                {
                    "player_id": 123,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "is_guest": True,
                    "guest_free_reason": "first_games",
                    "charged_amount": 0,
                    "charge_source": "none",
                }
            ],
        ).unwrap()

        row = test_db.conn.execute(
            """
            SELECT is_guest, guest_free_reason
            FROM game_participants
            WHERE game_poll_id = ? AND player_id = ?
            """,
            ("regular-guest", 123),
        ).fetchone()
        assert tuple(row) == (1, "first_games")

    def test_get_monthly_game_by_target_month_finds_closed_game(self) -> None:
        """Закрытый опрос блокирует повтор за целевой месяц, а не за месяц открытия."""
        db.init_db()
        assert db.create_game(
            poll_id="monthly-september",
            kind="monthly_subscription",
            status="closed",
            poll_template_id=None,
            poll_name_snapshot="monthly_subscription",
            question_snapshot="Абонемент?",
            chat_id=1,
            poll_message_id=20,
            opened_at="2026-08-31T19:00:00+00:00",
            target_month_snapshot="2026-09",
        )

        game = db.get_monthly_game_by_target_month("2026-09")

        assert game is not None
        assert game["poll_id"] == "monthly-september"
        assert db.get_monthly_game_by_target_month("2026-08") is None
        assert db.get_monthly_game_by_target_month("2026-10") is None

    def test_monthly_votes_and_stats(self, test_db: DB) -> None:
        save_poll_template(test_db, {"name": "Пятница", "message": "Игра"}).unwrap()
        template = get_poll_templates(test_db).unwrap()[0]
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname, balance) VALUES (1, 'u1', 'User 1', -150)"
        )
        test_db.conn.commit()

        create_game(
            test_db,
            poll_id="monthly-1",
            kind="monthly_subscription",
            status="open",
            poll_template_id=None,
            poll_name_snapshot="monthly_subscription",
            question_snapshot="Абонемент?",
            chat_id=1,
            poll_message_id=20,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()
        save_monthly_vote(test_db, "monthly-1", 1, [0, 1]).unwrap()
        game = get_open_monthly_game(test_db).unwrap()
        assert game is not None
        assert game["poll_id"] == "monthly-1"
        assert game["kind"] == "monthly_subscription"
        assert game["status"] == "open"
        assert game["chat_id"] == 1
        assert game["poll_message_id"] == 20

        create_game(
            test_db,
            poll_id="regular-1",
            kind="regular",
            status="closed",
            poll_template_id=int(template["id"]),
            poll_name_snapshot="Пятница",
            question_snapshot="Играем?",
            chat_id=1,
            poll_message_id=30,
            opened_at="2026-03-01T10:00:00+00:00",
        ).unwrap()
        close_game(
            test_db,
            "regular-1",
            closed_at="2026-03-02T10:00:00+00:00",
            final_message_id=31,
        ).unwrap()
        save_game_participants(
            test_db,
            "regular-1",
            [
                {
                    "player_id": 1,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "is_subscriber": False,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                    "balance_before": 0,
                    "balance_after": -150,
                }
            ],
        ).unwrap()

        summary = get_stats_summary(test_db, "2026-03").unwrap()
        poll_stats = get_poll_stats(test_db, int(template["id"]), "2026-03").unwrap()
        player_stats = get_player_stats(test_db, 1, "2026-03").unwrap()
        assert summary["games_count"] == 1
        assert poll_stats["games_count"] == 1
        assert player_stats["games_total"] == 1

    def test_single_game_income_stats_aggregates_paid_games(self, test_db: DB) -> None:
        save_poll_template(
            test_db,
            {
                "name": "Понедельник",
                "message": "Игра",
                "cost": 150,
                "cost_per_game": 1500,
            }
        ).unwrap()
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "cost": 150,
                "cost_per_game": 1500,
            }
        ).unwrap()
        monday, friday = get_poll_templates(test_db).unwrap()

        _create_closed_game_with_participants(
            test_db,
            poll_id="mon-1",
            template_id=int(monday["id"]),
            closed_at="2026-03-02T10:00:00+00:00",
            cost_per_game_snapshot=1500,
            participants=[
                {
                    "player_id": 1,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                },
                {
                    "player_id": 2,
                    "roster_bucket": "main",
                    "sort_order": 2,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                },
                {
                    "player_id": 3,
                    "roster_bucket": "main",
                    "sort_order": 3,
                    "is_subscriber": True,
                    "charged_amount": 0,
                    "charge_source": "subscription",
                },
            ],
        ).unwrap()
        _create_closed_game_with_participants(
            test_db,
            poll_id="mon-2",
            template_id=int(monday["id"]),
            closed_at="2026-03-09T10:00:00+00:00",
            cost_per_game_snapshot=1500,
            participants=[
                {
                    "player_id": 4,
                    "roster_bucket": "reserve",
                    "sort_order": 1,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                },
                {
                    "player_id": 5,
                    "roster_bucket": "booked",
                    "sort_order": 2,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                },
            ],
        ).unwrap()
        _create_closed_game_with_participants(
            test_db,
            poll_id="fri-1",
            template_id=int(friday["id"]),
            closed_at="2026-03-06T10:00:00+00:00",
            cost_per_game_snapshot=1500,
            participants=[
                {
                    "player_id": 6,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                }
            ],
        ).unwrap()
        _create_closed_game_with_participants(
            test_db,
            poll_id="free-1",
            template_id=int(friday["id"]),
            closed_at="2026-03-13T10:00:00+00:00",
            cost_per_game_snapshot=0,
            participants=[
                {
                    "player_id": 7,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                }
            ],
        ).unwrap()

        stats = get_single_game_income_stats(test_db, months_back=3, before_month="2026-04").unwrap()

        assert stats["global"]["games_count"] == 3
        assert stats["global"]["single_game_charges"] == 4
        assert stats["global"]["single_game_sum"] == 600
        assert stats["global"]["avg_income_per_game"] == 200
        monday_stats = stats["by_poll_template_id"][int(monday["id"])]
        assert monday_stats["games_count"] == 2
        assert monday_stats["single_game_charges"] == 3
        assert monday_stats["single_game_sum"] == 450
        assert monday_stats["avg_income_per_game"] == 225

        # В первом составе три игрока основы, во втором только резерв и
        # ожидание. Вторую игру нельзя исключать из среднего по основе.
        hall = get_poll_stats(test_db, monday["id"], "2026-03").unwrap()
        assert hall["avg_main"] == 1.5
        assert hall["avg_interest"] == 2.5
        assert hall["last_game"] == "2026-03-09T10:00:00+00:00"
        assert hall["poll_name_snapshot"] == f"Зал {monday['id']}"

    def test_single_game_income_stats_respects_before_month(self, test_db: DB) -> None:
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра",
                "cost": 150,
                "cost_per_game": 1500,
            },
        ).unwrap()
        template = get_poll_templates(test_db).unwrap()[0]

        _create_closed_game_with_participants(
            test_db,
            poll_id="old-game",
            template_id=int(template["id"]),
            closed_at="2026-03-06T10:00:00+00:00",
            cost_per_game_snapshot=1500,
            participants=[
                {
                    "player_id": 1,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "charged_amount": 150,
                    "charge_source": "single_game",
                }
            ],
        ).unwrap()
        _create_closed_game_with_participants(
            test_db,
            poll_id="target-month-game",
            template_id=int(template["id"]),
            closed_at="2026-04-03T10:00:00+00:00",
            cost_per_game_snapshot=1500,
            participants=[
                {
                    "player_id": 2,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "charged_amount": 300,
                    "charge_source": "single_game",
                }
            ],
        ).unwrap()

        stats = get_single_game_income_stats(test_db, months_back=3, before_month="2026-04").unwrap()

        assert stats["global"]["games_count"] == 1
        assert stats["global"]["single_game_sum"] == 150

    def test_save_and_get_poll_templates(self, test_db: DB) -> None:
        """Проверка сохранения и получения шаблона опроса с подписчиками."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (123, "user123", "User 123"),
        )
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (456, "user456", "User 456"),
        )
        test_db.conn.commit()
        template: PollTemplateInput = {
            "name": "Test Poll",
            "message": "Test Message",
            "open_day": "mon",
            "open_hour_utc": 10,
            "open_minute_utc": 0,
            "game_day": "tue",
            "game_hour_utc": 18,
            "game_minute_utc": 30,
            "subs": [123, 456],
        }
        save_poll_template(test_db, template).unwrap()

        templates = get_poll_templates(test_db).unwrap()
        assert len(templates) == 1
        assert isinstance(templates[0]["id"], int)
        assert templates[0]["name"] == "Test Poll"
        assert templates[0]["message"] == "Test Message"
        assert templates[0]["open_day"] == "mon"
        # При строковых аннотациях TypedDict не распознаёт NotRequired.
        # Вход допускает сокращённую запись, но все ключи результата обязательны.
        assert PollTemplateInput.__required_keys__ == {"name", "message"}
        assert templates[0].keys() == PollTemplate.__required_keys__
        # Цены и флаг не передавали на входе. Их значения должен вернуть
        # сам адаптер БД, иначе тест скроет потерю поля при сборке шаблона.
        assert templates[0]["cost"] == 0
        assert templates[0]["cost_per_game"] == 0
        assert templates[0]["enabled"] == 1
        assert set(templates[0]["subs"]) == {123, 456}

    def test_save_and_get_poll_templates_with_enabled_flag(self, test_db: DB) -> None:
        """Проверка сохранения признака enabled у шаблона."""
        template: PollTemplateInput = {
            "name": "Disabled Poll",
            "message": "Disabled Message",
            "place": None,
            "enabled": 0,
        }
        save_poll_template(test_db, template).unwrap()

        templates = get_poll_templates(test_db).unwrap()
        assert len(templates) == 1
        assert templates[0]["name"] == "Disabled Poll"
        assert templates[0]["enabled"] == 0
        # Место может быть NULL, а отсутствие подписок даёт пустой список.
        # Оба ключа остаются в результате даже у выключенного зала.
        assert templates[0]["place"] is None
        assert templates[0]["subs"] == []

    def test_update_poll_template(self, test_db: DB) -> None:
        """Проверка обновления существующего шаблона опроса."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (1, "user1", "User 1"),
        )
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (2, "user2", "User 2"),
        )
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (3, "user3", "User 3"),
        )
        test_db.conn.commit()
        template1: PollTemplateInput = {"name": "Test", "message": "Msg 1", "subs": [1, 2]}
        template2: PollTemplateInput = {"name": "Test", "message": "Msg 2", "subs": [2, 3]}

        # У первого зала две подписки: последняя вставка имеет rowid 2,
        # а при обновлении по имени должен вернуться ID зала 1.
        hall_id = save_poll_template(test_db, template1).unwrap()
        assert save_poll_template(test_db, template2) == Success(hall_id)

        templates = get_poll_templates(test_db).unwrap()
        assert len(templates) == 1
        assert templates[0]["id"] == hall_id
        assert templates[0]["message"] == "Msg 2"
        assert "subs" in templates[0]
        assert set(templates[0]["subs"]) == {2, 3}

    def test_add_poll_subscription_inserts_subscription(self, test_db: DB) -> None:
        """add_poll_subscription добавляет игрока в подписчики зала."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (123, "user123", "User 123"),
        )
        test_db.conn.commit()
        template_id = save_poll_template(test_db, {"name": "Пятница", "message": "Игра"}).unwrap()

        result = add_poll_subscription(test_db, template_id, 123)

        assert result == Success(None)
        template = get_poll_templates(test_db).unwrap()[0]
        assert "subs" in template
        assert template["subs"] == [123]

    def test_add_poll_subscription_returns_duplicate(self, test_db: DB) -> None:
        """В конфликте важны оба ключа: игрок может иметь подписку в другом зале."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (123, "user123", "User 123"),
        )
        test_db.conn.commit()
        template_id = save_poll_template(
            test_db,
            {"name": "Пятница", "message": "Игра"},
        ).unwrap()
        assert add_poll_subscription(test_db, template_id, 123) == Success(None)

        result = add_poll_subscription(test_db, template_id, 123)

        assert result == Failure(AlreadyExists("poll_subscription", (template_id, 123)))
        template = get_poll_templates(test_db).unwrap()[0]
        assert "subs" in template
        assert template["subs"] == [123]

    def test_add_poll_subscription_reports_missing_entities(self, test_db: DB) -> None:
        """Хелпер различает отсутствующий зал и отсутствующего игрока."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (123, "user123", "User 123"),
        )
        test_db.conn.commit()
        template_id = save_poll_template(test_db, {"name": "Пятница", "message": "Игра"}).unwrap()

        assert add_poll_subscription(test_db, 999, 123) == Failure(NotFound("hall", 999))
        assert add_poll_subscription(test_db, template_id, 999) == Failure(NotFound("player", 999))

    def test_update_poll_template_by_id_allows_rename(self, test_db: DB) -> None:
        """Обновление по id должно переименовывать шаблон без создания дубля."""
        template_id = save_poll_template(test_db, {"name": "Old", "message": "Msg 1"}).unwrap()

        updated_id = save_poll_template(
            test_db,
            {
                "id": template_id,
                "name": "New",
                "message": "Msg 2",
                "cost": 200,
                "cost_per_game": 2500,
                "enabled": 0,
            },
            match_by="id",
        ).unwrap()

        templates = get_poll_templates(test_db).unwrap()
        assert updated_id == template_id
        assert len(templates) == 1
        assert templates[0]["name"] == "New"
        assert templates[0]["message"] == "Msg 2"
        assert templates[0]["cost"] == 200
        assert templates[0]["cost_per_game"] == 2500
        assert templates[0]["enabled"] == 0

    def test_update_poll_template_by_id_does_not_insert_missing_id(self, test_db: DB) -> None:
        """Обновление по неизвестному id не должно создавать новый шаблон."""
        result = save_poll_template(
            test_db,
            {"id": 999, "name": "Missing", "message": "Msg"},
            match_by="id",
        )

        assert result == Failure(NotFound("hall", 999))
        assert get_poll_templates(test_db).unwrap() == []

    def test_update_poll_template_by_id_rejects_duplicate_name(self, test_db: DB) -> None:
        """Переименование по id в занятое имя должно быть отклонено."""
        first_id = save_poll_template(test_db, {"name": "First", "message": "Msg 1"}).unwrap()
        second_id = save_poll_template(test_db, {"name": "Second", "message": "Msg 2"}).unwrap()

        result = save_poll_template(
            test_db,
            {"id": second_id, "name": "First", "message": "Conflict"},
            match_by="id",
        )

        templates = get_poll_templates(test_db).unwrap()
        assert result == Failure(AlreadyExists("hall", "First"))
        assert len(templates) == 2
        assert {template["name"] for template in templates} == {"First", "Second"}
        assert first_id != second_id

    def test_foreign_keys_enforced_for_subscriptions(self, test_db: DB) -> None:
        """Проверка, что FK реально enforced на runtime."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (1, "user", "User"),
        )
        test_db.conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            test_db.conn.execute(
                "INSERT INTO poll_subscriptions (poll_template_id, user_id) VALUES (?, ?)",
                (999, 1),
            )
            test_db.conn.commit()

    # В каждом случае меняем только нужную часть схемы рабочего API. Иначе
    # init_db может упасть из-за отсутствия другой таблицы и скрыть регрессию.
    def test_init_db_fails_on_legacy_poll_templates_schema(self) -> None:
        db.init_db()
        with db._connect() as conn:
            conn.execute("ALTER TABLE poll_templates RENAME COLUMN cost_per_game TO monthly_cost")

        with pytest.raises(sqlite3.DatabaseError, match="poll_templates: unexpected columns.*monthly_cost"):
            db.init_db()

    def test_init_db_fails_on_legacy_games_snapshot_column(self) -> None:
        db.init_db()
        with db._connect() as conn:
            conn.execute(
                "ALTER TABLE games RENAME COLUMN cost_per_game_snapshot TO monthly_cost_snapshot"
            )

        with pytest.raises(sqlite3.DatabaseError, match="games: unexpected columns.*monthly_cost_snapshot"):
            db.init_db()

    def test_init_db_fails_when_poll_template_id_is_not_primary_key(self) -> None:
        db.init_db()
        with db._connect() as conn:
            # CREATE TABLE AS сохраняет имена колонок, но не переносит первичный ключ.
            conn.execute("CREATE TABLE without_key AS SELECT * FROM poll_templates")
            conn.execute("DROP TABLE poll_templates")
            conn.execute("ALTER TABLE without_key RENAME TO poll_templates")

        with pytest.raises(sqlite3.DatabaseError, match="poll_templates: primary key"):
            db.init_db()
