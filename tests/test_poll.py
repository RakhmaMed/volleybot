"""Тесты для модуля poll и PollService."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramMigrateToChat
from aiogram.methods import SendPoll
from returns.result import Failure, Success

from src import db2
from src.config import MAX_PLAYERS, MIN_PLAYERS, RESERVE_PLAYERS
from src.db2 import DB
from src.poll import (
    PollData,
    PollRoster,
    VoterInfo,
    build_regular_poll_roster,
    sort_voters_by_update_id,
)
from src.services import PollService
from src.services.poll_service import calculate_subscription
from src.services.state import StateError
from src.types import (
    DBResult,
    NotFound,
    Player,
    PollCreationSpec,
    PollOpenResult,
    StorageFailure,
)
from tests.poll_templates import make_poll_template


def _save_regular_game(test_db: DB, poll_id: str, data: PollData) -> None:
    # Обновление и закрытие работают только с сохранённой игрой. Время
    # открытия в games обязательно даже для старых голосов без метки времени.
    db2.create_game(
        test_db,
        poll_id=poll_id,
        kind="regular",
        status="open",
        poll_template_id=data.poll_template_id,
        poll_name_snapshot=data.poll_name_snapshot or poll_id,
        question_snapshot="Играем?",
        chat_id=data.chat_id,
        poll_message_id=data.poll_msg_id,
        info_message_id=data.info_msg_id,
        opened_at=data.opened_at or "2026-04-01T10:00:00+00:00",
        game_date=data.game_date,
        last_info_text=data.last_message_text,
    ).unwrap()


def _prepare_close(test_db: DB, service: PollService, poll_id: str) -> None:
    # Обработчик голоса регистрирует и тех, с кого ничего не спишут.
    # Их внешние ключи нужны в составе резерва и листа ожидания.
    data = service._poll_data[poll_id]
    for voter in data.yes_voters:
        db2.ensure_player(test_db, voter.id).unwrap()
    _save_regular_game(test_db, poll_id, data)
    service.persist_state()


def _build_roster(
    test_db: DB,
    yes_voters: list[VoterInfo],
    *,
    subs: list[int] | None = None,
    opened_at: str = "2026-04-01T10:00:00+00:00",
    now: datetime | None = None,
) -> PollRoster:
    return build_regular_poll_roster(
        test_db,
        PollData(
            kind="regular",
            chat_id=1,
            poll_msg_id=2,
            yes_voters=yes_voters,
            subs=subs or [],
            opened_at=opened_at,
        ),
        now=now,
    )


def test_sort_voters_by_update_id_orders_updates():
    """Сортировка должна учитывать порядок update_id."""
    voters: list[VoterInfo] = [
        VoterInfo(id=2, name="@late", update_id=5),
        VoterInfo(id=1, name="@early", update_id=3),
        VoterInfo(id=3, name="@unknown", update_id=0),  # default update_id=0
    ]

    sorted_voters = sort_voters_by_update_id(voters)

    assert [v.id for v in sorted_voters] == [3, 1, 2]


def test_sort_voters_by_subscription():
    """Сортировка должна ставить подписчиков в начало списка."""
    voters: list[VoterInfo] = [
        VoterInfo(id=1, name="User1", update_id=10),
        VoterInfo(id=2, name="Sub1", update_id=20),
        VoterInfo(id=3, name="User2", update_id=5),
    ]
    subs = [2]  # Sub1 имеет подписку

    sorted_voters = sort_voters_by_update_id(voters, subs)

    # Sub1 (id=2) должен быть первым, несмотря на update_id=20
    # Затем User2 (id=3, update_id=5) и User1 (id=1, update_id=10)
    assert [v.id for v in sorted_voters] == [2, 3, 1]


def test_build_regular_poll_roster_applies_14h_subscription_priority(test_db: DB):
    roster = _build_roster(
        test_db,
        [
            VoterInfo(
                id=1,
                name="Regular",
                update_id=1,
                voted_at="2026-04-01T12:00:00+00:00",
            ),
            VoterInfo(
                id=2,
                name="Subscriber",
                update_id=2,
                voted_at="2026-04-01T13:00:00+00:00",
            ),
        ],
        subs=[2],
    )

    assert [entry.player_id for entry in roster.entries] == [2, 1]
    assert roster.entries[0].has_subscription_priority is True


def test_build_regular_poll_roster_ignores_subscriber_priority_after_14h(test_db: DB):
    roster = _build_roster(
        test_db,
        [
            VoterInfo(
                id=1,
                name="Regular",
                update_id=1,
                voted_at="2026-04-01T12:00:00+00:00",
            ),
            VoterInfo(
                id=2,
                name="Late Subscriber",
                update_id=2,
                voted_at="2026-04-02T01:00:01+00:00",
            ),
        ],
        subs=[2],
    )

    assert [entry.player_id for entry in roster.entries] == [1, 2]
    assert roster.entries[1].has_subscription_priority is False


def test_build_regular_poll_roster_keeps_early_subscriber_place_after_window(
    test_db: DB,
):
    data = PollData(
        kind="regular",
        chat_id=1,
        poll_msg_id=2,
        opened_at="2026-04-01T10:00:00+00:00",
        yes_voters=[
            VoterInfo(
                id=1,
                name="Regular",
                update_id=1,
                voted_at="2026-04-01T11:00:00+00:00",
            ),
            VoterInfo(
                id=2,
                name="Early Subscriber",
                update_id=2,
                voted_at="2026-04-01T12:00:00+00:00",
            ),
        ],
        subs=[2],
    )

    first_roster = build_regular_poll_roster(test_db, data)
    second_roster = build_regular_poll_roster(test_db, data)

    assert [entry.player_id for entry in first_roster.entries] == [2, 1]
    assert [entry.player_id for entry in second_roster.entries] == [2, 1]


def test_build_regular_poll_roster_keeps_guests_in_reserve_before_9_msk(test_db: DB):
    roster = _build_roster(
        test_db,
        [
            VoterInfo(id=1, name="Member", update_id=1),
            VoterInfo(id=2, name="Guest", update_id=2, is_guest=True),
        ],
        opened_at="2026-04-01T16:00:00+00:00",
        now=datetime.fromisoformat("2026-04-02T05:59:00+00:00"),
    )

    member = next(entry for entry in roster.entries if entry.player_id == 1)
    guest = next(entry for entry in roster.entries if entry.player_id == 2)
    assert member.roster_bucket == "main"
    assert guest.roster_bucket == "reserve"
    assert guest.sort_order == MAX_PLAYERS + 1


def test_build_regular_poll_roster_lets_guests_fill_main_after_9_msk(test_db: DB):
    roster = _build_roster(
        test_db,
        [
            VoterInfo(id=1, name="Member", update_id=1),
            VoterInfo(id=2, name="Guest", update_id=2, is_guest=True),
        ],
        opened_at="2026-04-01T16:00:00+00:00",
        now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
    )

    assert [entry.player_id for entry in roster.main_entries] == [1, 2]
    assert roster.entries[1].is_guest is True


def test_build_regular_poll_roster_guest_subscriber_does_not_beat_group_member(
    test_db: DB,
):
    roster = _build_roster(
        test_db,
        [
            VoterInfo(id=1, name="Member", update_id=2),
            VoterInfo(id=2, name="Guest Subscriber", update_id=1, is_guest=True),
        ],
        subs=[2],
        opened_at="2026-04-01T16:00:00+00:00",
        now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
    )

    assert [entry.player_id for entry in roster.entries] == [1, 2]


def test_build_regular_poll_roster_guests_wait_when_group_has_18_players(test_db: DB):
    voters = [VoterInfo(id=i, name=f"Member {i}", update_id=i) for i in range(1, 19)]
    voters.append(VoterInfo(id=100, name="Guest", update_id=1, is_guest=True))
    roster = _build_roster(
        test_db,
        voters,
        opened_at="2026-04-01T16:00:00+00:00",
        now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
    )

    guest = next(entry for entry in roster.entries if entry.player_id == 100)
    assert len(roster.main_entries) == MAX_PLAYERS
    assert guest.roster_bucket == "reserve"


class TestRosterProfiles:
    def test_profiles_are_read_once_per_snapshot(self, test_db: DB) -> None:
        # Переименование и платёж попадают в WAL между чтением двух игроков.
        # Список должен целиком остаться прежним, а итог уже видеть платёж.
        assert test_db.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db2.ensure_player(test_db, 1, "first", "Первый").unwrap()
        db2.ensure_player(test_db, 2, None, "Вторая").unwrap()
        voters = [VoterInfo(id=1, name="A"), VoterInfo(id=2, name="B")]
        service = PollService(test_db)
        read_player = db2.get_player_info
        reads: list[int] = []
        with closing(DB(test_db.path)) as writer:
            writer.conn.execute("PRAGMA busy_timeout = 0")

            def read(db: DB, user_id: int) -> DBResult[Player]:
                result = read_player(db, user_id)
                reads.append(user_id)
                if len(reads) == 1:
                    writer.conn.execute(
                        "UPDATE players SET fullname='Новое имя', balance=-150 WHERE id=2"
                    )
                return result

            with patch.object(db2, "get_player_info", read):
                roster = _build_roster(test_db, voters)
                live = service._build_live_roster_text(roster)
                assert reads == [1, 2]
                assert '<a href="tg://user?id=2">Вторая</a>' in live
                assert not test_db.conn.in_transaction
                final = service._build_final_roster_text(roster, [])
                assert reads == [1, 2, 1, 2]
                assert '<a href="tg://user?id=2">Вторая</a> (-150₽)' in final
        refreshed = _build_roster(test_db, voters)
        assert refreshed.entries[1].rendered_name == "Новое имя"

    async def test_failed_read_prevents_edit_and_preserves_votes(
        self, test_db: DB, mock_bot: MagicMock
    ) -> None:
        # Первый профиль существует, но второй запрос не выполнен. Даже при
        # наличии имён в голосах нельзя публиковать частичный список или
        # помечать его как уже отправленный. Время старого голоса не меняем.
        service = PollService(test_db)
        data = PollData(
            chat_id=-101,
            poll_msg_id=7,
            info_msg_id=8,
            opened_at="2026-04-01T16:00:00Z",
            yes_voters=[VoterInfo(id=1, name="A"), VoterInfo(id=2, name="B")],
            last_message_text="Прежний список",
        )
        service._poll_data["game"] = data
        previous = data.model_copy(deep=True)
        db2.ensure_player(test_db, 1, "first").unwrap()
        failure = StorageFailure("get_player_info", None, None, "ошибка чтения")
        with (
            patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock),
            patch.object(
                db2,
                "get_player_info",
                side_effect=[db2.get_player_info(test_db, 1), Failure(failure)],
            ),
            pytest.raises(StateError) as error,
        ):
            await service._update_players_list(mock_bot, "game")
        assert error.value.error == failure
        assert data == previous
        assert not test_db.conn.in_transaction
        mock_bot.edit_message_text.assert_not_called()

    def test_legacy_none_is_not_a_missing_profile(self, test_db: DB) -> None:
        # Старый API мог вернуть None и при отказе БД. Подставлять имя из
        # голоса можно только при явном NotFound от нового API.
        with (
            patch.object(db2, "get_player_info", return_value=None),
            pytest.raises(TypeError, match="get_player_info.*DBResult"),
        ):
            _build_roster(test_db, [VoterInfo(id=1, name="Имя из голоса")])
        assert not test_db.conn.in_transaction

    def test_failed_final_read_is_not_a_zero_balance(self, test_db: DB) -> None:
        # Имя из состава доступно, а свежего остатка уже нет. Это не старый
        # голос без счёта, поэтому прежний текст с нулём был бы недостоверным.
        db2.ensure_player(test_db, 1, "first").unwrap()
        roster = _build_roster(test_db, [VoterInfo(id=1, name="A")])
        test_db.conn.execute("ALTER TABLE players RENAME TO unavailable")
        with pytest.raises(StateError) as error:
            PollService(test_db)._build_final_roster_text(roster, [])
        assert isinstance(error.value.error, StorageFailure)
        assert not test_db.conn.in_transaction

    def test_subscription_uses_profile_and_single_game_reads_a_number(
        self, test_db: DB
    ) -> None:
        # Ручное имя и донат не должны попасть в username. Для абонемента
        # баланс читается с профилем, а для разового списания нужен только int.
        db2.ensure_player(test_db, 1, "alice", "Алиса").unwrap()
        db2.rename_player(test_db, 1, "Алиса К.").unwrap()
        db2.toggle_player_ball_donate(test_db, 1).unwrap()
        db2.update_player_balance(test_db, 1, -75).unwrap()
        entry = _build_roster(test_db, [VoterInfo(id=1, name="Старое имя")]).entries[0]
        service = PollService(test_db)
        with patch.object(db2, "get_player_balance") as read_balance:
            player = service._subscription_player(1)
            read_balance.assert_not_called()
        assert (player["name"], player["fullname"], player["balance"]) == (
            "alice",
            "Алиса К.",
            -75,
        )
        assert service._balance_before_single_game(entry) == -75
        assert db2.get_player_info(test_db, 1) == Success(player)

    @pytest.mark.parametrize("monthly", [False, True], ids=["regular", "monthly"])
    @pytest.mark.parametrize(
        "error",
        [NotFound("player", 99), StorageFailure("select", None, None, "ошибка чтения")],
        ids=["missing", "unavailable"],
    )
    def test_unconfirmed_account_after_ensure_stops_charge(
        self, test_db: DB, monthly: bool, error: NotFound | StorageFailure
    ) -> None:
        # В отличие от отображения старого голоса, после успешного ensure_player
        # отсутствие счёта запрещает расчёт. Это не подтверждённый ноль.
        entry = _build_roster(test_db, [VoterInfo(id=99, name="@new_user")]).entries[0]
        service = PollService(test_db)
        operation = "get_player_info" if monthly else "get_player_balance"
        with (
            patch.object(db2, operation, return_value=Failure(error)),
            pytest.raises(StateError, match="99") as raised,
        ):
            if monthly:
                service._subscription_player(99)
            else:
                service._balance_before_single_game(entry)
        assert raised.value.error == error
        assert db2.get_player_balance(test_db, 99) == Success(0)


class TestPollService:
    """Тесты для PollService."""

    def test_poll_service_initialization(self, test_db: DB):
        """Тест инициализации сервиса."""
        service = PollService(test_db)
        assert not service.has_active_polls()
        assert service.get_all_polls() == {}

    def test_poll_service_has_poll(self, test_db: DB):
        """Тест проверки существования опроса."""
        service = PollService(test_db)
        service._poll_data["test_id"] = PollData(
            chat_id=123, poll_msg_id=456, yes_voters=[], subs=[]
        )
        assert service.has_poll("test_id")
        assert not service.has_poll("nonexistent")

    def test_poll_service_get_poll_data(self, test_db: DB):
        """Тест получения данных опроса."""
        service = PollService(test_db)
        poll_data = PollData(chat_id=123, poll_msg_id=456, yes_voters=[], subs=[])
        service._poll_data["test_id"] = poll_data

        assert service.get_poll_data("test_id") == poll_data
        assert service.get_poll_data("nonexistent") is None

    def test_poll_service_delete_poll(self, test_db: DB):
        """Тест удаления опроса."""
        service = PollService(test_db)
        service._poll_data["test_id"] = PollData(
            chat_id=123, poll_msg_id=456, yes_voters=[], subs=[]
        )
        service._update_tasks["test_id"] = None

        service.delete_poll("test_id")

        assert not service.has_poll("test_id")
        assert "test_id" not in service._update_tasks

    def test_poll_service_clear_all_polls(self, test_db: DB):
        """Тест очистки всех опросов."""
        service = PollService(test_db)
        service._poll_data["poll1"] = PollData(
            chat_id=123, poll_msg_id=456, yes_voters=[], subs=[]
        )
        service._poll_data["poll2"] = PollData(
            chat_id=789, poll_msg_id=101, yes_voters=[], subs=[]
        )

        service.clear_all_polls()

        assert not service.has_active_polls()
        assert service._update_tasks == {}

    @pytest.mark.asyncio
    @patch("src.utils.asyncio.sleep", new_callable=AsyncMock)
    async def test_safe_send_message_retries_on_network_error(
        self, mock_sleep, test_db: DB
    ):
        """Фоновая отправка сообщения должна ретраиться после сетевого сбоя."""
        service = PollService(test_db)
        bot = AsyncMock(spec=Bot)
        bot.send_message = AsyncMock(
            side_effect=[OSError("temporary network issue"), MagicMock(message_id=42)]
        )

        message = await service._safe_send_message(
            bot,
            chat_id=123,
            text="test",
            action_name="test background send",
        )

        assert message is not None
        assert message.message_id == 42
        assert bot.send_message.await_count == 2
        mock_sleep.assert_awaited_once()

    def test_poll_service_update_voters(self, test_db: DB):
        """Тест обновления raw-списка голосующих."""
        service = PollService(test_db)
        service._poll_data["test_id"] = PollData(
            chat_id=123,
            poll_msg_id=456,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=[VoterInfo(id=1, name="User1", update_id=1)],
            subs=[2],  # User2 будет подписчиком
        )

        # Добавляем нового голосующего (подписчика)
        result = service.update_voters(
            "test_id",
            2,
            "User2",
            2,
            "2026-04-01T12:00:00+00:00",
            True,
        )
        assert len(result) == 2
        assert result[0].id == 1
        assert result[1].id == 2
        assert result[1].voted_at == "2026-04-01T12:00:00+00:00"

        # Убираем голосующего
        result = service.update_voters(
            "test_id",
            2,
            "User2",
            3,
            "2026-04-01T12:05:00+00:00",
            False,
        )
        assert len(result) == 1
        assert result[0].id == 1

    def test_resolve_target_month_prefers_saved_value(self, test_db: DB):
        """Проверяет, что фиксированный target_month имеет приоритет над fallback-логикой."""
        service = PollService(test_db)
        data = PollData(
            kind="monthly_subscription",
            chat_id=1,
            poll_msg_id=2,
            yes_voters=[],
            subs=[],
            target_month="2026-04",
        )
        assert service._resolve_target_month(data) == "2026-04"

    def test_resolve_target_month_uses_opened_at_next_month(self, test_db: DB):
        """Проверяет fallback: target_month вычисляется как следующий месяц от opened_at."""
        service = PollService(test_db)
        data = PollData(
            kind="monthly_subscription",
            chat_id=1,
            poll_msg_id=2,
            yes_voters=[],
            subs=[],
            opened_at="2026-01-31T23:55:00+00:00",
        )
        assert service._resolve_target_month(data) == "2026-02"

    def test_build_regular_poll_spec_uses_current_db_values(self, test_db: DB):
        """Spec обычного опроса должен собираться из актуальных данных шаблона."""
        db2.ensure_player(test_db, 10, "user10").unwrap()
        db2.ensure_player(test_db, 20, "user20").unwrap()
        hall_id = db2.save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Играем в пятницу?",
                "place": "Академия",
                "cost": 150,
                "cost_per_game": 1800,
                "subs": [10, 20],
                "enabled": 1,
            },
        ).unwrap()

        service = PollService(test_db)
        spec = service.build_regular_poll_spec(hall_id)

        assert spec is not None
        assert spec.kind == "regular"
        assert spec.poll_name == "Пятница"
        assert spec.question == "Играем в пятницу?"
        assert spec.subs == (10, 20)
        assert spec.place_snapshot == "Академия"
        assert spec.cost_snapshot == 150
        assert spec.cost_per_game_snapshot == 1800
        assert spec.poll_template_id == hall_id

    def test_monthly_poll_omits_hall_without_remaining_games(self, test_db: DB):

        hall = db2.save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра?",
                "cost": 150,
                "game_day": "fri",
            },
        ).unwrap()
        for day in (1, 8, 15, 22, 29):
            db2.add_game_skip(test_db, f"2027-01-{day:02}", hall).unwrap()
        service = PollService(test_db)
        assert service.build_monthly_subscription_poll_spec("2027-01") is None
        assert service.build_monthly_subscription_poll_spec("2027-02") is not None

    def test_build_monthly_subscription_poll_spec_filters_paid_enabled_polls(
        self, test_db: DB
    ):
        """Spec месячного опроса должен включать только enabled платные залы."""
        service = PollService(test_db)

        with (
            patch(
                "src.services.poll_service.get_poll_templates",
                return_value=[
                    make_poll_template(
                        "Понедельник",
                        1,
                        game_day="mon",
                        game_hour_utc=15,
                        game_minute_utc=30,
                        cost=100,
                        cost_per_game=1500,
                    ),
                    make_poll_template(
                        "Выключенный", 2, cost=100, cost_per_game=1500, enabled=0
                    ),
                    # Аренда сама по себе не делает вход платным для игроков.
                    make_poll_template("Бесплатный", 3, cost=0, cost_per_game=1500),
                ],
            ),
            patch(
                "src.services.poll_service.get_next_month_str", return_value="2026-05"
            ),
        ):
            spec = service.build_monthly_subscription_poll_spec()

        assert spec is not None
        assert spec.kind == "monthly_subscription"
        assert spec.question == (
            "Абонемент на 2026-05.\n"
            "Выберите игры для подписки. Можно выбрать несколько вариантов."
        )
        assert spec.options == ("Понедельник — 18:30 МСК", "Смотреть результат")
        assert spec.option_poll_names == ("Понедельник", None)
        assert spec.target_month_snapshot == "2026-05"

    def test_build_monthly_subscription_poll_spec_uses_explicit_target_month(
        self, test_db: DB
    ):
        """Явный месяц не должен пересчитываться относительно текущей даты."""
        service = PollService(test_db)

        with (
            patch(
                "src.services.poll_service.get_poll_templates",
                return_value=[
                    make_poll_template(
                        "Пятница",
                        game_day="fri",
                        game_hour_utc=16,
                        cost=100,
                        cost_per_game=1500,
                    )
                ],
            ),
            patch("src.services.poll_service.get_next_month_str") as get_next_month,
        ):
            spec = service.build_monthly_subscription_poll_spec("2026-09")

        assert spec is not None
        assert spec.target_month_snapshot == "2026-09"
        assert spec.question.startswith("Абонемент на 2026-09.\n")
        get_next_month.assert_not_called()

    def test_build_monthly_subscription_poll_spec_rejects_invalid_target_month(
        self, test_db: DB
    ):
        """Явный месяц должен строго соответствовать календарному YYYY-MM."""
        service = PollService(test_db)

        with pytest.raises(ValueError, match="YYYY-MM"):
            service.build_monthly_subscription_poll_spec("2026-13")

    def test_build_monthly_subscription_poll_spec_returns_none_without_paid_polls(
        self, test_db: DB
    ):
        """Если нет enabled платных залов, monthly spec не строится."""
        service = PollService(test_db)

        with patch(
            "src.services.poll_service.get_poll_templates",
            return_value=[make_poll_template("Бесплатный", game_hour_utc=17, cost=0)],
        ):
            assert service.build_monthly_subscription_poll_spec() is None


@pytest.mark.asyncio
async def test_close_monthly_subscription_uses_fixed_target_month(test_db: DB):
    """
    Проверяет, что при закрытии monthly poll используется зафиксированный target_month,
    а не текущая дата на момент закрытия.
    """
    service = PollService(test_db)
    data = PollData(
        kind="monthly_subscription",
        chat_id=-1001234567890,
        poll_msg_id=123,
        info_msg_id=124,
        yes_voters=[],
        subs=[],
        option_poll_names=["Пятница", "Среда", None],
        monthly_votes={101: [0], 102: [1]},
        target_month="2026-02",
    )

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=999))

    with (
        patch("src.services.poll_service.load_monthly_votes", return_value={}),
        patch(
            "src.services.poll_service.get_poll_templates",
            return_value=[
                make_poll_template("Пятница", 1, game_day="fri", cost_per_game=1500),
                make_poll_template(
                    "Понедельник", 2, game_day="mon", enabled=0, cost_per_game=1500
                ),
                make_poll_template(
                    "Среда", 3, game_day="wed", enabled=0, cost_per_game=1500
                ),
                make_poll_template("Вторник", 4, game_day="tue", cost_per_game=1500),
            ],
        ),
        patch("src.services.poll_service.save_poll_template") as save_template,
        patch("src.services.poll_service.get_fund_balance", return_value=0),
        patch(
            "src.services.poll_service.calculate_subscription",
            wraps=calculate_subscription,
        ) as mock_calculate,
        patch.object(service, "_apply_subscription_charges", return_value=[]),
        patch("src.services.poll_service.close_game"),
    ):
        await service._close_monthly_subscription_poll(
            mock_bot, "monthly-test", "monthly_subscription", data
        )

    args = mock_calculate.call_args.args
    # 3-й позиционный аргумент calculate_subscription — это target_month.
    assert args[2] == "2026-02"
    assert [p["name"] for p in args[0]] == ["Пятница"]
    save_template.assert_called_once_with(test_db, args[0][0])
    assert args[0][0]["subs"] == [101]
    assert "Комбо" not in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
class TestSendPollSpec:
    """Тесты для функции send_poll_spec."""

    @staticmethod
    def _regular_spec() -> PollCreationSpec:
        return PollCreationSpec(
            kind="regular",
            poll_name="test_poll",
            question="Test question",
            options=("Да", "Нет"),
            allows_multiple_answers=False,
            subs=(11, 22),
            option_poll_names=(),
            poll_template_id=1,
            place_snapshot="Academy",
            cost_snapshot=150,
            cost_per_game_snapshot=1800,
            target_month_snapshot=None,
        )

    async def test_send_poll_spec_when_bot_disabled(self, test_db: DB, mock_bot):
        """Тест отправки spec при выключенном боте."""
        service = PollService(test_db)

        result = await service.send_poll_spec(
            mock_bot,
            chat_id=-1001234567890,
            spec=self._regular_spec(),
            bot_enabled=False,
        )

        assert result == PollOpenResult(-1001234567890)
        mock_bot.send_poll.assert_not_called()

    @pytest.mark.parametrize("info_id", [124, None])
    async def test_send_poll_spec_success(
        self, mock_bot, test_db: DB, info_id: int | None
    ):
        # Telegram мог принять опрос, но не отправить сообщение с составом.
        # Само голосование всё равно нужно сохранить и восстановить.
        service = PollService(test_db)
        db2.save_poll_template(
            test_db, {"name": "Template", "message": "Template question"}
        ).unwrap()

        mock_poll_message = MagicMock()
        mock_poll_message.poll.id = "test_poll_id"
        mock_poll_message.message_id = 123
        mock_bot.send_poll = AsyncMock(return_value=mock_poll_message)
        info = MagicMock(message_id=info_id) if info_id is not None else None
        mock_bot.send_message = AsyncMock(return_value=info)
        mock_bot.pin_chat_message = AsyncMock()

        spec = self._regular_spec()
        result = await service.send_poll_spec(
            mock_bot,
            chat_id=-1001234567890,
            spec=spec,
            bot_enabled=True,
        )

        assert result == PollOpenResult(-1001234567890, "test_poll_id")
        mock_bot.send_poll.assert_called_once()
        mock_bot.send_message.assert_called_once()
        mock_bot.pin_chat_message.assert_called_once()
        assert service.has_poll("test_poll_id")
        poll_data = service.get_poll_data("test_poll_id")
        assert poll_data is not None
        assert poll_data.yes_voters == []
        assert poll_data.subs == [11, 22]
        game = db2.get_game(test_db, "test_poll_id").unwrap()
        assert game["status"] == "open"
        assert game["poll_message_id"] == 123
        assert game["info_message_id"] == info_id
        assert game["poll_template_id"] == 1
        assert game["place_snapshot"] == "Academy"
        assert game["cost_snapshot"] == 150
        assert game["cost_per_game_snapshot"] == 1800
        assert json.loads(game["options_json"]) == ["Да", "Нет"]
        # Подтверждение должно означать, что и игра, и её начальный состав
        # уже сохранены. Одной записи в памяти для перезапуска недостаточно.
        cached = db2.load_state(test_db, db2.POLL_STATE_KEY).unwrap()
        assert isinstance(cached, dict)
        assert cached["test_poll_id"]["subs"] == [11, 22]
        assert cached["test_poll_id"]["info_msg_id"] == info_id

    @pytest.mark.parametrize(
        "poll", [None, MagicMock(id="")], ids=["missing", "empty-id"]
    )
    async def test_missing_telegram_poll_id_cannot_confirm_open(
        self, test_db: DB, mock_bot, poll
    ):
        # Одного message_id недостаточно. Без poll.id нельзя связать будущие
        # голоса с игрой, поэтому в БД и активных опросах ничего не появляется.
        mock_bot.send_poll = AsyncMock(
            return_value=MagicMock(message_id=123, poll=poll)
        )
        service = PollService(test_db)
        result = await service.send_poll_spec(
            mock_bot, -101, self._regular_spec(), True
        )
        assert result == PollOpenResult(-101)
        mock_bot.send_message.assert_not_called()
        mock_bot.pin_chat_message.assert_not_called()
        assert not service.has_active_polls()
        assert db2.get_open_games(test_db) == Success([])
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(None)

    async def test_send_poll_spec_handles_migration(self, mock_bot, test_db: DB):
        """Тест обработки миграции группы в супергруппу."""
        service = PollService(test_db)

        new_chat_id = -1009876543210
        migration_error = TelegramMigrateToChat(
            method=SendPoll(
                chat_id=-1001234567890,
                question="Test question",
                options=["Option 1", "Option 2"],
            ),
            message="Migration",
            migrate_to_chat_id=new_chat_id,
        )

        mock_bot.send_poll = AsyncMock(side_effect=migration_error)
        mock_bot.send_message = AsyncMock()

        with patch("src.services.poll_service.save_error_dump"):
            result = await service.send_poll_spec(
                mock_bot,
                chat_id=-1001234567890,
                spec=self._regular_spec(),
                bot_enabled=True,
            )

        # Планировщику нужен новый адрес группы, хотя голосование не началось.
        assert result == PollOpenResult(new_chat_id)
        assert db2.get_open_games(test_db) == Success([])
        mock_bot.send_message.assert_called_once()

    async def test_send_poll_spec_handles_general_error(self, mock_bot, test_db: DB):
        """Тест обработки общей ошибки при отправке spec."""
        from aiogram.exceptions import TelegramAPIError

        service = PollService(test_db)

        mock_bot.send_poll = AsyncMock(
            side_effect=TelegramAPIError(method=MagicMock(), message="Network error")
        )
        mock_bot.send_message = AsyncMock()

        with (
            patch("src.services.poll_service.ADMIN_USER_ID", 777),
            patch("src.services.poll_service.save_error_dump") as mock_save,
        ):
            result = await service.send_poll_spec(
                mock_bot,
                chat_id=-1001234567890,
                spec=self._regular_spec(),
                bot_enabled=True,
            )

            assert result == PollOpenResult(-1001234567890)
            assert not service.has_active_polls()
            assert db2.get_open_games(test_db) == Success([])
            mock_save.assert_called_once()
            mock_bot.send_message.assert_called_once()
            assert mock_bot.send_message.call_args.kwargs["chat_id"] == 777
            assert (
                "chat_id: <code>-1001234567890</code>"
                in (mock_bot.send_message.call_args.kwargs["text"])
            )

    @pytest.mark.parametrize("table", ["games", "kv_store"])
    async def test_send_poll_spec_notifies_admin_when_db_save_fails(
        self, test_db: DB, mock_bot, table: str
    ):
        # AFTER с RAISE(FAIL) сохраняет вставку до отката всей транзакции.
        # Если при отказе записи кэша останется игра, после перезапуска
        # бот начнёт управлять опросом, о потере которого сообщил.
        service = PollService(test_db)
        db2.save_poll_template(
            test_db, {"name": "Template", "message": "Template question"}
        ).unwrap()
        test_db.conn.execute(f"""
            CREATE TEMP TRIGGER fail_open AFTER INSERT ON {table}
            BEGIN SELECT RAISE(FAIL, 'сбой открытия'); END
        """)

        mock_poll_message = MagicMock()
        mock_poll_message.poll.id = "test_poll_id"
        mock_poll_message.message_id = 123
        mock_bot.send_poll = AsyncMock(return_value=mock_poll_message)
        mock_bot.send_message = AsyncMock(
            side_effect=[MagicMock(message_id=124), MagicMock(message_id=999)]
        )
        mock_bot.pin_chat_message = AsyncMock()

        with patch("src.services.poll_service.ADMIN_USER_ID", 777):
            result = await service.send_poll_spec(
                mock_bot,
                chat_id=-1001234567890,
                spec=self._regular_spec(),
                bot_enabled=True,
            )

        assert result == PollOpenResult(-1001234567890)
        assert not service.has_poll("test_poll_id")
        assert not test_db.conn.in_transaction
        assert db2.get_game(test_db, "test_poll_id") == Failure(
            NotFound("game", "test_poll_id")
        )
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(None)
        assert mock_bot.send_message.await_count == 2
        admin_call = mock_bot.send_message.await_args_list[1]
        assert admin_call.kwargs["chat_id"] == 777
        assert "не сохранился в БД" in admin_call.kwargs["text"]
        assert "test_poll_id" in admin_call.kwargs["text"]

    @pytest.mark.parametrize(
        "operation", ["get_open_game_by_template_id", "get_poll_templates"]
    )
    async def test_open_regular_poll_aborts_on_read_error(
        self, test_db: DB, mock_bot, operation: str
    ):
        # Оба чтения предшествуют Telegram. Ошибка проверки дубликата или
        # чтения шаблона не равнозначна успешному поиску с пустым ответом.
        failure = StorageFailure(operation, None, None, "ошибка чтения")
        with (
            patch.object(db2, operation, return_value=Failure(failure)),
            pytest.raises(StateError) as error,
        ):
            await PollService(test_db).open_regular_poll(mock_bot, -101, 1, True)
        assert error.value.error == failure
        mock_bot.send_poll.assert_not_called()

    @pytest.mark.parametrize("disabled", [False, True], ids=["missing", "disabled"])
    async def test_open_regular_poll_skips_unavailable_hall(
        self, test_db: DB, mock_bot, disabled: bool
    ):
        # Шаблон могли удалить или выключить после регистрации задачи.
        # При исправном чтении это штатный пропуск, без отправки и подтверждения.
        if disabled:
            assert db2.save_poll_template(
                test_db, {"name": "Пятница", "message": "Играем?", "enabled": 0}
            ) == Success(1)
        result = await PollService(test_db).open_regular_poll(mock_bot, -101, 1, True)
        assert result == PollOpenResult(-101)
        mock_bot.send_poll.assert_not_called()

    async def test_open_regular_poll_does_not_confirm_duplicate(
        self, test_db: DB, mock_bot
    ):
        # После первого открытия новый экземпляр сервиса ещё не знает об игре.
        # Только проверка в БД защитит от повторной отправки по тому же шаблону.
        hall_id = db2.save_poll_template(
            test_db, {"name": "Пятница", "message": "Играем?"}
        ).unwrap()
        message = MagicMock(message_id=123)
        message.poll.id = "first"
        mock_bot.send_poll = AsyncMock(return_value=message)
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=124))
        first = await PollService(test_db).open_regular_poll(
            mock_bot, -101, hall_id, True
        )
        assert first == PollOpenResult(-101, "first")
        other = PollService(test_db)
        assert await other.open_regular_poll(
            mock_bot, -101, hall_id, True
        ) == PollOpenResult(-101)
        mock_bot.send_poll.assert_awaited_once()
        other.load_persisted_state()
        assert list(other.get_all_polls()) == ["first"]

    async def test_skip_during_publication_prevents_confirmation(
        self, test_db: DB, mock_bot: MagicMock
    ) -> None:
        # Дату исключили, когда запрос в Telegram уже ушёл. Полученный ID
        # нужен для отмены, но возвращать его как подтверждение открытия нельзя.
        hall = db2.save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра?",
                "game_day": "fri",
                "game_hour_utc": 16,
            },
        ).unwrap()

        async def send_poll(**kwargs: object) -> MagicMock:
            assert not test_db.conn.in_transaction
            db2.add_game_skip(test_db, "2026-04-03", hall).unwrap()
            return MagicMock(message_id=7, poll=MagicMock(id="skipped"))

        service = PollService(test_db)
        mock_bot.send_poll.side_effect = send_poll
        mock_bot.send_message.return_value.message_id = 8
        with patch("src.services.poll_service.datetime") as clock:
            clock.now.return_value = datetime.fromisoformat("2026-04-02T10:00:00Z")
            result = await service.open_regular_poll(mock_bot, -101, hall, True)
        assert result == PollOpenResult(-101)
        assert not service.has_active_polls()
        assert db2.get_game(test_db, "skipped").unwrap()["status"] == "cancelled"
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success({})
        mock_bot.stop_poll.assert_awaited_once_with(chat_id=-101, message_id=7)
        assert (
            "03.04.2026 в 19:00 МСК" in mock_bot.send_message.await_args.kwargs["text"]
        )

    async def test_open_regular_poll_uses_fresh_subscriptions(
        self, mock_bot, test_db: DB
    ):
        """open_regular_poll должен брать subs из БД в момент открытия."""
        db2.ensure_player(test_db, 1, "user1").unwrap()
        db2.ensure_player(test_db, 2, "user2").unwrap()
        db2.ensure_player(test_db, 3, "user3").unwrap()
        hall_id = db2.save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Старый текст",
                "subs": [1],
                "enabled": 1,
            },
        ).unwrap()
        db2.save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Новый текст",
                "subs": [2, 3],
                "enabled": 1,
            },
        ).unwrap()

        service = PollService(test_db)
        with patch.object(
            service,
            "send_poll_spec",
            AsyncMock(return_value=PollOpenResult(-1001234567890, "friday")),
        ) as mock_send:
            result = await service.open_regular_poll(
                mock_bot,
                -1001234567890,
                hall_id,
                True,
            )

        assert result == PollOpenResult(-1001234567890, "friday")
        mock_send.assert_awaited_once()
        await_args = mock_send.await_args
        assert await_args is not None
        spec = await_args.args[2]
        assert isinstance(spec, PollCreationSpec)
        assert spec.question == "Новый текст"
        assert spec.subs == (2, 3)


@pytest.mark.asyncio
class TestUpdatePlayersList:
    """Тесты для функции update_players_list."""

    async def test_update_players_list_empty(self, test_db: DB, mock_bot):
        """Тест обновления списка при отсутствии голосов."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[],
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        call_args = mock_bot.edit_message_text.call_args
        assert "⏳ Идёт сбор голосов..." in call_args.kwargs["text"]

    async def test_update_players_list_less_than_required(self, test_db: DB, mock_bot):
        """Тест обновления списка при недостаточном количестве игроков."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        voters: list[VoterInfo] = [
            VoterInfo(id=1, name="@user1"),
            VoterInfo(id=2, name="@user2"),
        ]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        call_args = mock_bot.edit_message_text.call_args
        assert f"{len(voters)}/{MIN_PLAYERS}" in call_args.kwargs["text"]
        assert "@user1" in call_args.kwargs["text"]
        assert "@user2" in call_args.kwargs["text"]

        # После перезапуска нужны оба голоса и тот же текст, что Telegram
        # уже принял. Иначе первое обновление повторно изменит сообщение.
        sent = call_args.kwargs["text"]
        assert db2.get_game(test_db, poll_id).unwrap()["last_info_text"] == sent
        restarted = PollService(test_db)
        restarted.load_persisted_state()
        restored = restarted.get_poll_data(poll_id)
        assert restored is not None and restored.last_message_text == sent
        assert [v.id for v in restored.yes_voters] == [1, 2]
        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await restarted._update_players_list(mock_bot, poll_id)
        mock_bot.edit_message_text.assert_awaited_once()

    @pytest.mark.parametrize(
        "event", ["UPDATE OF last_info_text ON games", "INSERT ON kv_store"]
    )
    async def test_update_players_list_rolls_back_both_texts_on_write_failure(
        self, test_db: DB, mock_bot: MagicMock, event: str
    ) -> None:
        # Telegram уже принял текст, но одна из двух записей не удалась.
        # Особенно важен отказ второй записи: после перезапуска games и
        # poll_state должны содержать одну и ту же прежнюю версию списка.
        service = PollService(test_db)
        data = PollData(
            chat_id=-101,
            poll_msg_id=7,
            info_msg_id=8,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=[
                VoterInfo(id=12, name="Алиса", voted_at="2026-04-01T10:10:00Z")
            ],
        )
        service._poll_data["game"] = data
        _save_regular_game(test_db, "game", data)
        service.persist_state()
        before = db2.load_state(test_db, db2.POLL_STATE_KEY).unwrap()
        test_db.conn.execute(
            f"CREATE TEMP TRIGGER fail_write BEFORE {event} "
            "BEGIN SELECT RAISE(ABORT, 'нет места'); END"
        )
        with (
            patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(StateError) as error,
        ):
            await service._update_players_list(mock_bot, "game")
        assert isinstance(error.value.error, StorageFailure)
        assert "нет места" in error.value.error.detail
        mock_bot.edit_message_text.assert_awaited_once()
        assert not test_db.conn.in_transaction
        assert service.get_poll_data("game") is data
        assert data.last_message_text == "⏳ Идёт сбор голосов..."
        game = db2.get_game(test_db, "game").unwrap()
        assert game["last_info_text"] == "⏳ Идёт сбор голосов..."
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(before)

    async def test_update_players_list_reports_missing_game_after_cache_restore(
        self, test_db: DB, mock_bot: MagicMock
    ) -> None:
        # Старый опрос можно восстановить по одному poll_state. Но отсутствие
        # строки игры при записи нового текста нельзя считать успехом или
        # затирать прежний кэш, по которому опрос ещё можно восстановить.
        cached = {
            "legacy": {
                "chat_id": -101,
                "poll_msg_id": 7,
                "info_msg_id": 8,
                "last_message_text": "Прежний список",
            }
        }
        db2.save_state(test_db, db2.POLL_STATE_KEY, cached).unwrap()
        service = PollService(test_db)
        service.load_persisted_state()
        with (
            patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(StateError) as error,
        ):
            await service._update_players_list(mock_bot, "legacy")
        assert error.value.error == NotFound("game", "legacy")
        assert not test_db.conn.in_transaction
        restored = service.get_poll_data("legacy")
        assert restored is not None and restored.last_message_text == "Прежний список"
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(cached)

    async def test_update_players_list_ignores_late_reply_after_close(
        self, test_db: DB, mock_bot: MagicMock
    ) -> None:
        # Пока Telegram редактировал список, закрытие уже удалило опрос.
        # Запоздалый ответ не должен вернуть запись в poll_state или задачи.
        service = PollService(test_db)
        data = PollData(chat_id=-101, poll_msg_id=7, info_msg_id=8)
        service._poll_data["game"] = data
        _save_regular_game(test_db, "game", data)

        async def close_during_edit(**kwargs: object) -> bool:
            assert not test_db.conn.in_transaction
            db2.close_game(
                test_db, "game", closed_at="2026-04-02T10:00:00+00:00"
            ).unwrap()
            service.delete_poll("game")
            service.persist_state()
            return True

        mock_bot.edit_message_text = AsyncMock(side_effect=close_during_edit)
        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, "game")
        assert not service.has_poll("game")
        assert "game" not in service._update_tasks
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success({})
        game = db2.get_game(test_db, "game").unwrap()
        assert game["last_info_text"] == "⏳ Идёт сбор голосов..."

    async def test_update_players_list_keeps_votes_after_telegram_failure(
        self, test_db: DB, mock_bot: MagicMock
    ) -> None:
        # Новый голос должен пережить сбой сети. Если отметить неотправленный
        # список как опубликованный, перезапуск уже не исправит сообщение.
        service = PollService(test_db)
        data = PollData(
            chat_id=-101,
            poll_msg_id=7,
            info_msg_id=8,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=[VoterInfo(id=12, name="Алиса")],
        )
        service._poll_data["game"] = data
        _save_regular_game(test_db, "game", data)
        mock_bot.edit_message_text = AsyncMock(side_effect=TimeoutError)
        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, "game")
        assert mock_bot.edit_message_text.await_count == 3
        game = db2.get_game(test_db, "game").unwrap()
        assert game["last_info_text"] == "⏳ Идёт сбор голосов..."
        restarted = PollService(test_db)
        restarted.load_persisted_state()
        restored = restarted.get_poll_data("game")
        assert restored is not None
        assert restored.last_message_text == "⏳ Идёт сбор голосов..."
        assert [v.id for v in restored.yes_voters] == [12]

    async def test_update_players_list_links_player_without_username(
        self, mock_bot, test_db: DB
    ):
        """Игрок без username должен выводиться ссылкой на профиль по ID."""
        test_db.conn.execute(
            "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?)",
            (11, "Мадя", "Мадя"),
        )

        service = PollService(test_db)
        poll_id = "test_no_username_link"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[VoterInfo(id=11, name="@Мадя")],
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        text = mock_bot.edit_message_text.call_args.kwargs["text"]
        assert '<a href="tg://user?id=11">Мадя</a>' in text
        assert "(@Мадя)" not in text

    async def test_update_players_list_with_reserves(self, test_db: DB, mock_bot):
        """Тест обновления списка с запасными игроками."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        voters: list[VoterInfo] = [
            VoterInfo(id=i, name=f"@user{i}") for i in range(MAX_PLAYERS + 5)
        ]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        call_args = mock_bot.edit_message_text.call_args
        assert "✅ <b>Список игроков:</b>" in call_args.kwargs["text"]
        assert "🕗 <b>Запасные игроки:</b>" in call_args.kwargs["text"]
        # Должен использоваться HTML parse_mode
        assert call_args.kwargs.get("parse_mode") == "HTML"

    async def test_update_players_list_skips_if_no_info_msg(
        self, test_db: DB, mock_bot
    ):
        """Тест пропуска обновления при отсутствии info_msg_id."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=None,  # Нет info_msg_id
            yes_voters=[],
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        # Без info_msg_id обновление должно быть пропущено
        mock_bot.edit_message_text.assert_not_called()

    async def test_update_players_list_skips_if_text_unchanged(
        self, test_db: DB, mock_bot
    ):
        """Тест пропуска обновления при неизменном тексте."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        text = (
            "⏳ Идёт сбор голосов...\n\n⭐️ — абонемент\n🏐 — донат на мяч\n🙋 — гость"
        )
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[],
            last_message_text=text,
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_not_called()
        assert service._update_tasks[poll_id] is None


@pytest.mark.asyncio
class TestClosePoll:
    """Тесты для функции close_poll."""

    @pytest.fixture
    def paid_poll(self, test_db: DB, mock_bot: MagicMock) -> PollService:
        hall = db2.save_poll_template(
            test_db, {"name": "Пятница", "message": "Игра?", "cost": 150}
        ).unwrap()
        service = PollService(test_db)
        service._poll_data["paid"] = PollData(
            chat_id=-101,
            poll_msg_id=7,
            info_msg_id=8,
            poll_name_snapshot="Пятница",
            poll_template_id=hall,
            game_date="2026-04-03",
            opened_at="2026-04-02T10:00:00Z",
            yes_voters=[
                VoterInfo(id=1, name="Алиса"),
                VoterInfo(id=2, name="Борис"),
                VoterInfo(id=3, name="Гость", is_guest=True),
            ],
        )
        _prepare_close(test_db, service, "paid")
        db2.update_player_balance(test_db, 1, 150).unwrap()
        mock_bot.send_message.return_value.message_id = 9
        return service

    @pytest.mark.parametrize(
        "operation",
        [
            "get_game",
            "create_backup",
            "get_game_skips",
            "get_poll_templates",
            "ensure_player",
            "get_player_balance",
            "count_player_regular_participations",
        ],
    )
    async def test_unconfirmed_data_stops_close(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
        operation: str,
    ) -> None:
        # История гостя читается после расчёта двух платных мест. Если отказ
        # принять за отсутствие игр, гость получит льготу, а деньги уже уйдут.
        error = StorageFailure(operation, None, None, "нет доступа")
        with patch.object(db2, operation, return_value=Failure(error)) as failed:
            assert await paid_poll.close_poll(mock_bot, "paid") is False
        failed.assert_called_once()
        if operation in ("get_game", "create_backup", "get_game_skips"):
            mock_bot.stop_poll.assert_not_awaited()
        mock_bot.send_message.assert_not_awaited()
        assert db2.get_player_balance(test_db, 1) == Success(150)
        assert test_db.conn.execute("SELECT 1 FROM transactions").fetchone() is None
        assert db2.get_game(test_db, "paid").unwrap()["status"] == "open"
        assert paid_poll.has_poll("paid")

    @pytest.mark.parametrize(
        "event",
        [
            "UPDATE OF balance ON players WHEN NEW.id = 2",
            "INSERT ON transactions WHEN NEW.player_id = 2",
            "INSERT ON game_participants WHEN NEW.player_id = 2",
            "UPDATE OF status ON games",
            "UPDATE ON kv_store WHEN NEW.key = 'poll_state'",
        ],
    )
    async def test_close_rolls_back_whole_game_and_can_retry(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
        event: str,
    ) -> None:
        # Сбой на втором игроке обнаружит отдельный коммит первого списания.
        # RAISE(FAIL) сам не откатывает уже выполненные изменения SQLite.
        before = db2.load_state(test_db, db2.POLL_STATE_KEY).unwrap()
        data = paid_poll.get_poll_data("paid")
        test_db.conn.execute(f"""
            CREATE TEMP TRIGGER fail_close AFTER {event}
            BEGIN SELECT RAISE(FAIL, 'сбой записи'); END
        """)
        assert await paid_poll.close_poll(mock_bot, "paid") is False
        assert not test_db.conn.in_transaction
        assert paid_poll.get_poll_data("paid") is data
        assert data is not None and data.status == "open"
        assert db2.get_game(test_db, "paid").unwrap()["status"] == "open"
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success(before)
        assert dict(test_db.conn.execute("SELECT id, balance FROM players")) == {
            1: 150,
            2: 0,
            3: 0,
        }
        assert test_db.conn.execute("SELECT 1 FROM transactions").fetchone() is None
        assert (
            test_db.conn.execute("SELECT 1 FROM game_participants").fetchone() is None
        )
        mock_bot.send_message.assert_not_awaited()
        mock_bot.delete_message.assert_not_awaited()

        test_db.conn.execute("DROP TRIGGER fail_close")
        assert await paid_poll.close_poll(mock_bot, "paid") is True
        assert db2.get_player_balance(test_db, 1) == Success(0)
        assert db2.get_player_balance(test_db, 2) == Success(-150)
        assert (
            test_db.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        )

    async def test_cancelled_during_stop_cannot_be_charged(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
    ) -> None:
        # Между чтением и ответом Telegram статус изменился в БД. Одной
        # проверки объекта в памяти для защиты от списания недостаточно.
        async def cancel(**kwargs: object) -> bool:
            assert not test_db.conn.in_transaction
            db2.close_game(
                test_db, "paid", status="cancelled", closed_at="2026-04-03T15:00:00Z"
            ).unwrap()
            return True

        mock_bot.stop_poll.side_effect = cancel
        assert await paid_poll.close_poll(mock_bot, "paid") is False
        assert db2.get_game(test_db, "paid").unwrap()["status"] == "cancelled"
        assert db2.get_player_balance(test_db, 1) == Success(150)
        mock_bot.send_message.assert_not_awaited()

    async def test_skip_at_restart_cancels_regular_poll_without_charging(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
    ) -> None:
        # Исключение появилось уже после публикации. При восстановлении
        # обычная задача закрытия обязана учесть его до расчёта за игру.
        db2.add_game_skip(test_db, "2026-04-03").unwrap()
        paid_poll.load_persisted_state()
        assert await paid_poll.close_poll(mock_bot, "paid") is False
        assert db2.get_game(test_db, "paid").unwrap()["status"] == "cancelled"
        assert not paid_poll.has_poll("paid")
        assert test_db.conn.execute("SELECT 1 FROM transactions").fetchone() is None
        mock_bot.send_message.assert_awaited_once()
        assert "Игра отменена" in mock_bot.send_message.await_args.kwargs["text"]

    async def test_publication_failure_cannot_repeat_charges(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
    ) -> None:
        # Во время публикации уже можно получить второе закрытие. Даже если
        # Telegram не примет отчёт, состав и списания должны пережить рестарт.
        async def fail_send(bot: Bot, **kwargs: object) -> None:
            assert not test_db.conn.in_transaction
            assert not paid_poll.has_poll("paid")
            assert db2.get_game(test_db, "paid").unwrap()["status"] == "closed"
            assert db2.get_player_balance(test_db, 1) == Success(0)
            assert await paid_poll.close_poll(mock_bot, "paid") is False

        with patch.object(
            paid_poll, "_safe_send_message", side_effect=fail_send
        ) as send:
            assert await paid_poll.close_poll(mock_bot, "paid") is True
        assert send.await_count >= 1
        mock_bot.delete_message.assert_not_awaited()
        assert db2.get_game(test_db, "paid").unwrap()["final_message_id"] is None
        paid_poll.load_persisted_state()
        assert not paid_poll.has_poll("paid")
        assert (
            test_db.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        )

    async def test_failure_saving_final_message_does_not_reopen_game(
        self,
        test_db: DB,
        paid_poll: PollService,
        mock_bot: MagicMock,
    ) -> None:
        # ID сообщения известен только после отправки. Отказ второй записи
        # нужно отличать от отката расчёта: повторный запуск уже не спишет.
        test_db.conn.execute("""
            CREATE TEMP TRIGGER fail_message AFTER UPDATE OF final_message_id ON games
            WHEN NEW.final_message_id IS NOT NULL
            BEGIN SELECT RAISE(FAIL, 'нет места'); END
        """)
        with pytest.raises(StateError, match="final_message_id"):
            await paid_poll.close_poll(mock_bot, "paid")
        assert await paid_poll.close_poll(mock_bot, "paid") is False
        assert db2.get_game(test_db, "paid").unwrap()["status"] == "closed"
        assert db2.get_player_balance(test_db, 1) == Success(0)
        assert (
            test_db.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        )

    async def test_close_poll_no_active_polls(self, test_db: DB, mock_bot):
        """Тест закрытия опроса при отсутствии активных опросов."""
        service = PollService(test_db)

        assert await service.close_poll(mock_bot, "test_poll_id") is False

        mock_bot.stop_poll.assert_not_called()

    async def test_close_poll_success(self, mock_bot, test_db: DB):
        """Тест успешного закрытия опроса."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        voters: list[VoterInfo] = [VoterInfo(id=1, name="@user1")]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        assert await service.close_poll(mock_bot, poll_id) is True

        mock_bot.stop_poll.assert_called_once()
        mock_bot.send_message.assert_called_once()
        mock_bot.delete_message.assert_called_once()
        # Проверяем, что send_message вызван с reply_to_message_id
        call_args = mock_bot.send_message.call_args
        assert call_args.kwargs["reply_to_message_id"] == 123
        assert not service.has_poll(poll_id)
        game = db2.get_game(test_db, poll_id).unwrap()
        assert game["status"] == "closed" and game["final_message_id"] == 125
        assert db2.load_state(test_db, db2.POLL_STATE_KEY) == Success({})

    async def test_close_poll_with_full_team(self, mock_bot, test_db: DB):
        """Тест закрытия опроса с полным составом."""
        service = PollService(test_db)
        poll_id = "test_poll_id"
        voters: list[VoterInfo] = [
            VoterInfo(id=i, name=f"@user{i}") for i in range(MAX_PLAYERS + 5)
        ]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        assert await service.close_poll(mock_bot, poll_id) is True

        call_args = mock_bot.send_message.call_args
        assert "✅" in call_args.kwargs["text"]
        assert "Запасные" in call_args.kwargs["text"]
        # Должен использоваться HTML parse_mode
        assert call_args.kwargs.get("parse_mode") == "HTML"
        # Должен быть reply_to_message_id
        assert call_args.kwargs["reply_to_message_id"] == 123

    async def test_close_poll_with_booked_warns_players_not_to_come(
        self, mock_bot, test_db: DB
    ):
        """Для листа ожидания бот должен явно сообщать, что мест не осталось."""
        db2.save_poll_template(
            test_db,
            {
                "name": "test_poll_id",
                "message": "Текст",
                "cost": 100,
            },
        ).unwrap()
        reserve_id = MAX_PLAYERS + 1
        booked_id = MAX_PLAYERS + RESERVE_PLAYERS + 1
        db2.ensure_player(test_db, reserve_id, f"user{reserve_id}").unwrap()
        db2.ensure_player(test_db, booked_id, f"user{booked_id}").unwrap()
        db2.update_player_balance(test_db, reserve_id, 250).unwrap()
        db2.update_player_balance(test_db, booked_id, 400).unwrap()

        service = PollService(test_db)
        poll_id = "test_poll_id"
        voters: list[VoterInfo] = [
            VoterInfo(id=i, name=f"@user{i}")
            for i in range(MAX_PLAYERS + RESERVE_PLAYERS + 2)
        ]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        with patch.object(service, "_send_admin_report", new_callable=AsyncMock):
            assert await service.close_poll(mock_bot, poll_id) is True

        call_args = mock_bot.send_message.call_args
        text = call_args.kwargs["text"]
        assert "Лист ожидания" in text
        assert (
            "Игроков в листе ожидания просим остаться дома и не нарушать правила."
            in text
        )
        assert f"@user{reserve_id} (150₽)" in text
        assert f"@user{booked_id} (400₽)" in text
        assert "💰 <b>Стоимость разового посещения:</b> 100₽" in text
        assert text.index("🙋 — гость") < text.index(
            "💰 <b>Стоимость разового посещения:</b> 100₽"
        )


@pytest.mark.asyncio
class TestProcessPaymentDeduction:
    """Списание при закрытии опроса и сохранение финансового итога в составе."""

    @staticmethod
    async def _close(
        test_db: DB,
        mock_bot: MagicMock,
        poll_name: str,
        voters: list[VoterInfo],
        *,
        cost: int | None = 150,
        subs: tuple[int, ...] = (),
    ) -> AsyncMock:
        # Отсутствие шаблона и явный нулевой тариф проверяются раздельно.
        # Индивидуальные балансы и голоса задаёт каждый сценарий до закрытия.
        hall_id = None
        if cost is not None:
            hall_id = db2.save_poll_template(
                test_db,
                {
                    "name": poll_name,
                    "message": "Играем?",
                    "cost": cost,
                    "subs": list(subs),
                },
            ).unwrap()
        data = PollData(
            chat_id=1,
            poll_msg_id=2,
            poll_name_snapshot=poll_name,
            poll_template_id=hall_id,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=voters,
            subs=list(subs),
        )
        _save_regular_game(test_db, "current", data)
        service = PollService(test_db)
        service._poll_data["current"] = data
        mock_bot.stop_poll = AsyncMock(return_value=True)
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=3))
        # Ровно в 09:00 МСК следующего дня гость уже может попасть в основу.
        # До этой границы тест добора проверял бы оплату резервного игрока.
        with (
            patch("src.poll.datetime", wraps=datetime) as clock,
            patch.object(
                service, "_send_admin_report", new_callable=AsyncMock
            ) as report,
        ):
            clock.now.return_value = datetime.fromisoformat("2026-04-02T06:00:00+00:00")
            assert await service.close_poll(mock_bot, "current") is True
        assert db2.get_game(test_db, "current").unwrap()["status"] == "closed"
        return report

    @staticmethod
    def _participant(test_db: DB, player_id: int) -> sqlite3.Row:
        # Проверяем именно сохранённые данные. Предварительный расчёт может
        # оказаться верным, даже если итог для возврата не попал в БД.
        row = test_db.conn.execute(
            "SELECT * FROM game_participants WHERE game_poll_id = ? AND player_id = ?",
            ("current", player_id),
        ).fetchone()
        assert row is not None
        return row

    @staticmethod
    def _guest_history(test_db: DB, player_id: int, count: int) -> None:
        # Право на бесплатную игру зависит от числа фактических участий.
        # Закрываем прошлые игры и сохраняем гостя в основном составе каждой.
        for index in range(count):
            poll_id = f"guest{player_id}-{index}"
            _save_regular_game(
                test_db,
                poll_id,
                PollData(
                    chat_id=1, poll_msg_id=10 + index, opened_at="2026-03-01T10:00:00Z"
                ),
            )
            db2.close_game(test_db, poll_id, closed_at="2026-03-01T12:00:00Z").unwrap()
            db2.save_game_participants(
                test_db,
                poll_id,
                [
                    {
                        "player_id": player_id,
                        "roster_bucket": "main",
                        "sort_order": 1,
                        "is_guest": True,
                        "guest_free_reason": "first_games",
                    }
                ],
            ).unwrap()

    async def test_poll_not_in_config_skips_deduction(self, mock_bot, test_db: DB):
        # У старой игры может не быть шаблона. Нельзя списать с игрока
        # произвольную цену другого зала или отправить отчёт о списании.
        db2.ensure_player(test_db, 1, "user1").unwrap()
        db2.update_player_balance(test_db, 1, 200).unwrap()
        db2.save_poll_template(
            test_db, {"name": "Другой зал", "message": "Игра?", "cost": 150}
        ).unwrap()
        report = await self._close(
            test_db,
            mock_bot,
            "Несуществующий опрос",
            [VoterInfo(id=1, name="@user1")],
            cost=None,
        )
        report.assert_not_called()
        assert db2.get_player_balance(test_db, 1) == Success(200)
        assert self._participant(test_db, 1)["charged_amount"] == 0
        assert test_db.conn.execute("SELECT * FROM transactions").fetchall() == []

    async def test_free_poll_skips_deduction(self, mock_bot, test_db: DB):
        # При нулевом тарифе игрок остаётся в составе. Даже проводка на
        # ноль исказила бы историю, поэтому проверяем и её отсутствие.
        db2.ensure_player(test_db, 2, "user2").unwrap()
        db2.update_player_balance(test_db, 2, 500).unwrap()
        report = await self._close(
            test_db,
            mock_bot,
            "Бесплатный зал",
            [VoterInfo(id=2, name="@user2")],
            cost=0,
        )
        report.assert_not_called()
        assert db2.get_player_balance(test_db, 2) == Success(500)
        assert self._participant(test_db, 2)["charge_source"] == "none"
        assert test_db.conn.execute("SELECT * FROM transactions").fetchall() == []

    async def test_deducts_from_integer_balance(self, mock_bot, test_db: DB):
        # Остатки до и после оплаты в отчёте должны совпадать с составом,
        # а разовая оплата не меняет общую кассу.
        db2.ensure_player(test_db, 2, "user2").unwrap()
        db2.update_player_balance(test_db, 2, 500).unwrap()
        report = await self._close(
            test_db, mock_bot, "Платный зал", [VoterInfo(id=2, name="@user2")]
        )
        assert db2.get_player_balance(test_db, 2) == Success(350)
        assert db2.get_fund_balance(test_db) == Success(0)
        row = self._participant(test_db, 2)
        assert (row["balance_before"], row["balance_after"]) == (500, 350)
        assert (row["charge_source"], row["charged_amount"]) == ("single_game", 150)
        report.assert_awaited_once()
        assert report.await_args is not None
        _, _, _, charged, _ = report.await_args.args
        assert len(charged) == 1
        assert charged[0]["old_balance"] == 500
        assert charged[0]["new_balance"] == 350

    async def test_skips_subscribers(self, mock_bot, test_db: DB):
        # Подписчик попадает в отдельный раздел отчёта. Повторно платить
        # за игру и получать разовый возврат при отмене он не должен.
        db2.ensure_player(test_db, 10, "sub_user").unwrap()
        db2.update_player_balance(test_db, 10, 200).unwrap()
        report = await self._close(
            test_db,
            mock_bot,
            "Зал с подпиской",
            [VoterInfo(id=10, name="@sub_user")],
            cost=100,
            subs=(10,),
        )
        assert db2.get_player_balance(test_db, 10) == Success(200)
        row = self._participant(test_db, 10)
        assert (row["charge_source"], row["charged_amount"]) == ("subscription", 0)
        report.assert_awaited_once()
        assert report.await_args is not None
        _, _, _, charged, subscribed_names = report.await_args.args
        assert charged == []
        assert any("@sub_user" in name for name in subscribed_names)

    async def test_new_player_starts_with_confirmed_zero(self, mock_bot, test_db: DB):
        # У нового игрока после ensure_player настоящий нулевой баланс. Отказ
        # чтения не должен имитировать этот сценарий и разрешать списание.
        assert db2.get_player_balance(test_db, 99) == Failure(NotFound("player", 99))
        report = await self._close(
            test_db,
            mock_bot,
            "Зал нового игрока",
            [VoterInfo(id=99, name="@new_user")],
            cost=50,
        )
        assert db2.get_player_balance(test_db, 99) == Success(-50)
        report.assert_awaited_once()
        assert report.await_args is not None
        _, _, _, charged, _ = report.await_args.args
        assert len(charged) == 1
        assert charged[0]["old_balance"] == 0
        assert charged[0]["new_balance"] == -50

    async def test_skips_booked_players_without_charge(self, mock_bot, test_db: DB):
        # Заполняем и основу, и резерв. Следующий по порядку игрок должен
        # остаться в ожидании без списания и без снимков его баланса.
        booked_id = MAX_PLAYERS + RESERVE_PLAYERS + 100
        db2.ensure_player(test_db, 1, "user1").unwrap()
        db2.ensure_player(test_db, booked_id, f"user{booked_id}").unwrap()
        db2.update_player_balance(test_db, 1, 500).unwrap()
        db2.update_player_balance(test_db, booked_id, 400).unwrap()
        voters = [
            VoterInfo(id=i, name=f"@user{i}")
            for i in range(1, MAX_PLAYERS + RESERVE_PLAYERS + 1)
        ]
        voters.append(VoterInfo(id=booked_id, name=f"@user{booked_id}"))
        report = await self._close(test_db, mock_bot, "Платный зал с перебором", voters)
        assert db2.get_player_balance(test_db, 1) == Success(350)
        assert db2.get_player_balance(test_db, booked_id) == Success(400)
        row = self._participant(test_db, booked_id)
        assert row["roster_bucket"] == "booked"
        assert row["charged_amount"] == 0
        assert row["charge_source"] == "none"
        assert row["balance_before"] is None
        assert row["balance_after"] is None
        report.assert_awaited_once()

    @pytest.mark.parametrize("previous_games", range(4))
    async def test_guest_first_four_games_are_free(
        self, mock_bot, test_db: DB, previous_games: int
    ):
        # У гостя в основе есть и основание для добора, и льгота новичка.
        # До четвёртой игры включительно приоритет у льготы новичка.
        db2.ensure_player(test_db, 200, "guest").unwrap()
        db2.update_player_balance(test_db, 200, 500).unwrap()
        self._guest_history(test_db, 200, previous_games)
        report = await self._close(
            test_db,
            mock_bot,
            "Платный гостевой зал",
            [VoterInfo(id=200, name="@guest", is_guest=True)],
        )
        assert db2.get_player_balance(test_db, 200) == Success(500)
        row = self._participant(test_db, 200)
        assert row["is_guest"] == 1
        assert row["guest_free_reason"] == "first_games"
        assert row["charged_amount"] == 0
        report.assert_not_called()

    async def test_guest_filling_min_players_is_free_after_four_games(
        self, mock_bot, test_db: DB
    ):
        # На пятой игре первоначальная льгота уже исчерпана. Гость в основе
        # играет бесплатно именно потому, что группа не набрала минимум.
        db2.ensure_player(test_db, 201, "guest201").unwrap()
        db2.update_player_balance(test_db, 201, 500).unwrap()
        self._guest_history(test_db, 201, 4)
        report = await self._close(
            test_db,
            mock_bot,
            "Платный добор",
            [VoterInfo(id=201, name="@guest201", is_guest=True)],
        )
        assert db2.get_player_balance(test_db, 201) == Success(500)
        row = self._participant(test_db, 201)
        assert row["guest_free_reason"] == "fill_min_players"
        assert row["charged_amount"] == 0
        report.assert_not_called()

    async def test_guest_after_four_games_outside_min_players_is_charged(
        self, mock_bot, test_db: DB
    ):
        # Ровно MIN_PLAYERS участников группы уже есть. Следующий гость
        # с четырьмя играми в истории оплачивает полный разовый тариф.
        db2.ensure_player(test_db, 202, "guest202").unwrap()
        db2.update_player_balance(test_db, 202, 500).unwrap()
        self._guest_history(test_db, 202, 4)
        voters = [
            VoterInfo(id=i, name=f"@member{i}") for i in range(1, MIN_PLAYERS + 1)
        ]
        voters.append(VoterInfo(id=202, name="@guest202", is_guest=True))
        report = await self._close(test_db, mock_bot, "Платный полный зал", voters)
        assert db2.get_player_balance(test_db, 202) == Success(350)
        row = self._participant(test_db, 202)
        assert row["guest_free_reason"] == "none"
        assert row["charged_amount"] == 150
        report.assert_awaited_once()


def test_refresh_restored_regular_polls_schedules_only_regular_with_info_msg(
    test_db: DB,
):
    # Без poll_state все три опроса восстанавливаются из games. Обновлять
    # можно только существующее сообщение со списком обычной игры.
    for poll_id, kind, message_id, info_id in (
        ("regular", "regular", 2, 3),
        ("monthly", "monthly_subscription", 4, 5),
        ("no_info", "regular", 6, None),
    ):
        db2.create_game(
            test_db,
            poll_id=poll_id,
            kind=kind,
            status="open",
            poll_template_id=None,
            poll_name_snapshot=poll_id,
            question_snapshot="Играем?",
            chat_id=1,
            poll_message_id=message_id,
            info_message_id=info_id,
            opened_at="2026-04-01T10:00:00+00:00",
        ).unwrap()
    service = PollService(test_db)
    service.load_persisted_state()
    assert set(service.get_all_polls()) == {"regular", "monthly", "no_info"}

    with (
        patch.object(service, "cancel_update_task") as cancel_mock,
        patch.object(service, "create_update_task") as create_mock,
    ):
        service.refresh_restored_regular_polls(MagicMock(spec=Bot))

    cancel_mock.assert_called_once_with("regular")
    create_mock.assert_called_once()
    assert create_mock.call_args.args[0] == "regular"


@pytest.mark.asyncio
class TestHtmlEscapingInPollTexts:
    """Тесты экранирования HTML в текстах опроса."""

    async def test_update_players_list_escapes_html(self, test_db: DB, mock_bot):
        """Имена игроков с HTML-символами должны экранироваться."""
        service = PollService(test_db)
        poll_id = "test_html_poll_id"
        voters: list[VoterInfo] = [
            VoterInfo(id=1, name="<User&1>"),
            VoterInfo(id=2, name="NormalUser"),
        ]
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        text = mock_bot.edit_message_text.call_args.kwargs["text"]
        assert "&lt;User&amp;1&gt;" in text
        assert "<User&1>" not in text

    async def test_update_players_list_includes_legend(self, test_db: DB, mock_bot):
        """Текст списка игроков должен содержать легенду эмодзи."""
        service = PollService(test_db)
        poll_id = "test_legend_poll_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[VoterInfo(id=1, name="User")],
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        text = mock_bot.edit_message_text.call_args.kwargs["text"]
        assert "⭐️ — абонемент" in text
        assert "🏐 — донат на мяч" in text

    async def test_update_players_list_refreshes_stale_subscription_badges(
        self, mock_bot, test_db: DB
    ):
        """Список игроков должен пересобирать звёзды по актуальным subs, а не по старому тексту."""
        db2.ensure_player(test_db, 1, "wrong_sub", "Wrong Sub").unwrap()
        db2.ensure_player(test_db, 2, "right_sub", "Right Sub").unwrap()

        service = PollService(test_db)
        poll_id = "test_stale_sub_badges"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=[
                VoterInfo(id=1, name="⭐️ Wrong Sub (@wrong_sub)", update_id=1),
                VoterInfo(id=2, name="Right Sub (@right_sub)", update_id=2),
            ],
            last_message_text="",
            subs=[2],
        )
        service._update_tasks[poll_id] = None
        _save_regular_game(test_db, poll_id, service._poll_data[poll_id])

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        text = mock_bot.edit_message_text.call_args.kwargs["text"]
        assert "1) ⭐️ Right Sub (@right_sub)" in text
        assert "2) Wrong Sub (@wrong_sub)" in text
        assert "⭐️ Wrong Sub (@wrong_sub)" not in text

    async def test_close_poll_includes_legend(self, mock_bot, test_db: DB):
        """Финальный текст опроса должен содержать легенду эмодзи."""
        service = PollService(test_db)
        poll_id = "test_close_poll_legend_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[VoterInfo(id=1, name="User")],
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        assert await service.close_poll(mock_bot, poll_id) is True

        mock_bot.send_message.assert_called_once()
        text = mock_bot.send_message.call_args.kwargs["text"]
        assert "⭐️ — абонемент" in text
        assert "🏐 — донат на мяч" in text

    async def test_close_poll_refreshes_stale_subscription_badges(
        self, mock_bot, test_db: DB
    ):
        """Финальный список должен пересобирать звёзды по актуальному subs."""
        db2.ensure_player(test_db, 1, "wrong_sub", "Wrong Sub").unwrap()
        db2.ensure_player(test_db, 2, "right_sub", "Right Sub").unwrap()

        service = PollService(test_db)
        poll_id = "test_close_poll_stale_sub_badges"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            opened_at="2026-04-01T10:00:00+00:00",
            yes_voters=[
                VoterInfo(id=1, name="⭐️ Wrong Sub (@wrong_sub)", update_id=1),
                VoterInfo(id=2, name="Right Sub (@right_sub)", update_id=2),
            ],
            last_message_text="",
            subs=[2],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        assert await service.close_poll(mock_bot, poll_id) is True

        text = mock_bot.send_message.call_args.kwargs["text"]
        assert "1) ⭐️ Right Sub (@right_sub)" in text
        assert "2) Wrong Sub (@wrong_sub)" in text
        assert "⭐️ Wrong Sub (@wrong_sub)" not in text

    async def test_close_poll_includes_payment_details(self, mock_bot, test_db: DB):
        """Финальный текст опроса должен содержать реквизиты для перевода."""
        service = PollService(test_db)
        poll_id = "test_close_poll_payment_details_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[VoterInfo(id=1, name="User")],
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        with (
            patch("src.services.poll_service.PAYMENT_NAME", "Rakhma"),
            patch("src.services.poll_service.PAYMENT_BANK", "TСберk"),
            patch("src.services.poll_service.PAYMENT_PHONE", "+79990000000"),
        ):
            assert await service.close_poll(mock_bot, poll_id) is True

        mock_bot.send_message.assert_called_once()
        text = mock_bot.send_message.call_args.kwargs["text"]
        assert "Реквизиты для перевода" in text
        assert "Rakhma" in text
        assert "TСберk" in text
        assert "+79990000000" in text

    async def test_close_poll_includes_charge_summary_and_subscriber_unchanged(
        self, mock_bot, test_db: DB
    ):
        """Финальный текст должен показывать списание и баланс только для разовых игроков."""
        poll_name = "Пятница в Академии"
        db2.save_poll_template(
            test_db,
            {
                "name": poll_name,
                "message": "Текст",
                "cost": 150,
            },
        ).unwrap()
        db2.ensure_player(test_db, 1, "regular_user", "Regular User").unwrap()
        db2.ensure_player(test_db, 2, "sub_user", "Sub User").unwrap()
        db2.update_player_balance(test_db, 2, 300).unwrap()

        service = PollService(test_db)
        service._poll_data[poll_name] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[
                VoterInfo(id=1, name="Regular User (@regular_user)", update_id=1),
                VoterInfo(id=2, name="Sub User (@sub_user)", update_id=2),
            ],
            last_message_text="",
            subs=[2],
        )
        _prepare_close(test_db, service, poll_name)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        with patch.object(service, "_send_admin_report", new_callable=AsyncMock):
            assert await service.close_poll(mock_bot, poll_name) is True

        mock_bot.send_message.assert_called_once()
        text = mock_bot.send_message.call_args.kwargs["text"]
        assert "1) Regular User (@regular_user) (-150₽)" in text
        assert "2) ⭐️ Sub User (@sub_user) (300₽)" in text
        assert "<b>Списано по 150₽" not in text
        assert "🔴 (баланс:" not in text
        assert "💰 <b>Стоимость разового посещения:</b> 150₽" in text
        assert "<b>Итого списано:</b> 150₽" in text
        assert text.index("🙋 — гость") < text.index(
            "💰 <b>Стоимость разового посещения:</b> 150₽"
        )

        assert db2.get_player_balance(test_db, 1) == Success(-150)
        assert db2.get_player_balance(test_db, 2) == Success(300)

    async def test_close_poll_escapes_payment_details(self, mock_bot, test_db: DB):
        """Реквизиты в финальном тексте должны экранироваться."""
        service = PollService(test_db)
        poll_id = "test_close_poll_escape_payment_details_id"
        service._poll_data[poll_id] = PollData(
            chat_id=-1001234567890,
            poll_msg_id=123,
            info_msg_id=124,
            yes_voters=[VoterInfo(id=1, name="User")],
            last_message_text="",
            subs=[],
        )
        _prepare_close(test_db, service, poll_id)

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=125))
        mock_bot.delete_message = AsyncMock()

        with (
            patch("src.services.poll_service.PAYMENT_NAME", "<Rakhma&Co>"),
            patch("src.services.poll_service.PAYMENT_BANK", '"Best<Bank>"'),
            patch("src.services.poll_service.PAYMENT_PHONE", "+7<999>&000"),
        ):
            assert await service.close_poll(mock_bot, poll_id) is True

        mock_bot.send_message.assert_called_once()
        text = mock_bot.send_message.call_args.kwargs["text"]
        assert "&lt;Rakhma&amp;Co&gt;" in text
        assert '"Best&lt;Bank&gt;"' in text
        assert "+7&lt;999&gt;&amp;000" in text
        assert "<Rakhma&Co>" not in text
        assert '"Best<Bank>"' not in text
        assert "+7<999>&000" not in text


def test_format_subscription_report_sorts_by_name(test_db: DB):
    """Итоговый отчёт должен сортировать список оплат по имени."""
    service = PollService(test_db)

    report = service._format_subscription_report(
        total_voters=3,
        summary_text="Сводка",
        charged_subscribers=[
            {"name": "Марат", "fullname": "Марат", "amount": 400, "old_balance": 0},
            {"name": "Алим", "fullname": "Алим", "amount": 300, "old_balance": 0},
            {"name": "Борис", "fullname": "Борис", "amount": 200, "old_balance": 0},
        ],
        fund_balance=1000,
    )

    assert report.index("Алим</a> - 300 ₽") < report.index("Борис</a> - 200 ₽")
    assert report.index("Борис</a> - 200 ₽") < report.index("Марат</a> - 400 ₽")


def test_format_hall_summary_adds_three_hall_combo_price(test_db: DB):
    """Сводка абонемента должна показывать тариф для 3 залов."""
    service = PollService(test_db)
    result = calculate_subscription(
        [make_poll_template(str(i), i, cost_per_game=1500) for i in range(1, 4)],
        {str(i): {101} for i in range(1, 4)},
        target_month="2026-02",
    )

    summary = service._format_hall_summary(result)

    assert f"Комбо (2 зала): <b>{result.tier_prices[2]} ₽</b>" in summary
    assert f"Комбо (3 зала): <b>{result.tier_prices[3]} ₽</b>" in summary


def test_format_subscription_report_adds_payment_details(test_db: DB):
    """Итоговый отчёт должен включать реквизиты для перевода."""
    service = PollService(test_db)

    with (
        patch("src.services.poll_service.PAYMENT_NAME", "Rakhma"),
        patch("src.services.poll_service.PAYMENT_BANK", "TСберk"),
        patch("src.services.poll_service.PAYMENT_PHONE", "+79990000000"),
    ):
        report = service._format_subscription_report(
            total_voters=1,
            summary_text="Сводка",
            charged_subscribers=[
                {"name": "Алим", "fullname": "Алим", "amount": 300, "old_balance": 50},
            ],
            fund_balance=1000,
        )

    assert "Реквизиты для перевода" in report
    assert "Rakhma" in report
    assert "TСберk" in report
    assert "+79990000000" in report


def test_format_subscription_report_adds_profile_links(test_db: DB):
    """Итоговый отчёт должен включать ссылки на профили игроков."""
    service = PollService(test_db)

    report = service._format_subscription_report(
        total_voters=1,
        summary_text="Сводка",
        charged_subscribers=[
            {
                "user_id": 12345,
                "name": "petya",
                "username": "petya",
                "fullname": "Петя",
                "amount": 300,
                "old_balance": 0,
            },
        ],
        fund_balance=1000,
    )

    assert '<a href="https://t.me/petya">Петя</a> - 300 ₽' in report
