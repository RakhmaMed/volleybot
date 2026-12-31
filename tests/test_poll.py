"""Тесты для модуля poll и PollService."""

import json
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramMigrateToChat
from aiogram.methods import SendPoll
from returns.result import Failure, Success

# Открытие, закрытие и списания переводятся отдельно от построения состава.
lazy from src.db import (
    add_game_skip,
    close_game,
    create_game,
    get_game,
    save_game_participants,
    save_poll_template,
)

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
from src.types import DBResult, NotFound, Player, PollCreationSpec, StorageFailure
from tests.poll_templates import make_poll_template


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
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Играем в пятницу?",
                "place": "Академия",
                "cost": 150,
                "cost_per_game": 1800,
                "subs": [10, 20],
                "enabled": 1,
            }
        )

        service = PollService(test_db)
        spec = service.build_regular_poll_spec(1)

        assert spec is not None
        assert spec.kind == "regular"
        assert spec.poll_name == "Пятница"
        assert spec.question == "Играем в пятницу?"
        assert spec.subs == (10, 20)
        assert spec.place_snapshot == "Академия"
        assert spec.cost_snapshot == 150
        assert spec.cost_per_game_snapshot == 1800
        assert spec.poll_template_id == 1

    def test_monthly_poll_omits_hall_without_remaining_games(self, test_db: DB):

        hall = save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Игра?",
                "cost": 150,
                "game_day": "fri",
            }
        )
        for day in (1, 8, 15, 22, 29):
            add_game_skip(test_db, f"2027-01-{day:02}", hall)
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

        assert result == -1001234567890
        mock_bot.send_poll.assert_not_called()

    async def test_send_poll_spec_success(self, mock_bot, test_db: DB):
        """Тест успешной отправки spec опроса."""
        service = PollService(test_db)
        save_poll_template(
            test_db, {"name": "Template", "message": "Template question"}
        )

        mock_poll_message = MagicMock()
        mock_poll_message.poll.id = "test_poll_id"
        mock_poll_message.message_id = 123
        mock_bot.send_poll = AsyncMock(return_value=mock_poll_message)
        mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=124))
        mock_bot.pin_chat_message = AsyncMock()

        spec = self._regular_spec()
        result = await service.send_poll_spec(
            mock_bot,
            chat_id=-1001234567890,
            spec=spec,
            bot_enabled=True,
        )

        assert result == -1001234567890
        mock_bot.send_poll.assert_called_once()
        mock_bot.send_message.assert_called_once()
        mock_bot.pin_chat_message.assert_called_once()
        assert service.has_poll("test_poll_id")
        poll_data = service.get_poll_data("test_poll_id")
        assert poll_data is not None
        assert poll_data.yes_voters == []
        assert poll_data.subs == [11, 22]
        game = get_game(test_db, "test_poll_id")
        assert game is not None
        assert game["poll_message_id"] == 123
        assert game["info_message_id"] == 124
        assert game["poll_template_id"] == 1
        assert game["place_snapshot"] == "Academy"
        assert game["cost_snapshot"] == 150
        assert game["cost_per_game_snapshot"] == 1800
        assert json.loads(game["options_json"]) == ["Да", "Нет"]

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

        result = await service.send_poll_spec(
            mock_bot,
            chat_id=-1001234567890,
            spec=self._regular_spec(),
            bot_enabled=True,
        )

        assert result == new_chat_id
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

            assert result == -1001234567890
            mock_save.assert_called_once()
            mock_bot.send_message.assert_called_once()
            assert mock_bot.send_message.call_args.kwargs["chat_id"] == 777
            assert (
                "chat_id: <code>-1001234567890</code>"
                in (mock_bot.send_message.call_args.kwargs["text"])
            )

    async def test_send_poll_spec_notifies_admin_when_db_save_fails(
        self, test_db: DB, mock_bot
    ):
        """При сбое create_game бот оставляет poll в чате и уведомляет админа."""
        service = PollService(test_db)

        mock_poll_message = MagicMock()
        mock_poll_message.poll.id = "test_poll_id"
        mock_poll_message.message_id = 123
        mock_bot.send_poll = AsyncMock(return_value=mock_poll_message)
        mock_bot.send_message = AsyncMock(
            side_effect=[MagicMock(message_id=124), MagicMock(message_id=999)]
        )
        mock_bot.pin_chat_message = AsyncMock()

        with (
            patch("src.services.poll_service.create_game", return_value=False),
            patch("src.services.poll_service.ADMIN_USER_ID", 777),
        ):
            result = await service.send_poll_spec(
                mock_bot,
                chat_id=-1001234567890,
                spec=self._regular_spec(),
                bot_enabled=True,
            )

        assert result == -1001234567890
        assert not service.has_poll("test_poll_id")
        assert mock_bot.send_message.await_count == 2
        admin_call = mock_bot.send_message.await_args_list[1]
        assert admin_call.kwargs["chat_id"] == 777
        assert "не сохранился в БД" in admin_call.kwargs["text"]
        assert "test_poll_id" in admin_call.kwargs["text"]

    async def test_open_regular_poll_uses_fresh_subscriptions(
        self, mock_bot, test_db: DB
    ):
        """open_regular_poll должен брать subs из БД в момент открытия."""
        db2.ensure_player(test_db, 1, "user1").unwrap()
        db2.ensure_player(test_db, 2, "user2").unwrap()
        db2.ensure_player(test_db, 3, "user3").unwrap()
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Старый текст",
                "subs": [1],
                "enabled": 1,
            }
        )
        save_poll_template(
            test_db,
            {
                "name": "Пятница",
                "message": "Новый текст",
                "subs": [2, 3],
                "enabled": 1,
            }
        )

        service = PollService(test_db)
        with patch.object(
            service,
            "send_poll_spec",
            AsyncMock(return_value=-1001234567890),
        ) as mock_send:
            result = await service.open_regular_poll(
                mock_bot,
                -1001234567890,
                1,
                True,
            )

        assert result == -1001234567890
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
            yes_voters=voters,
            last_message_text="",
            subs=[],
        )
        service._update_tasks[poll_id] = None

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_called_once()
        call_args = mock_bot.edit_message_text.call_args
        assert f"{len(voters)}/{MIN_PLAYERS}" in call_args.kwargs["text"]
        assert "@user1" in call_args.kwargs["text"]
        assert "@user2" in call_args.kwargs["text"]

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

        mock_bot.edit_message_text = AsyncMock()

        with patch("src.services.poll_service.asyncio.sleep", new_callable=AsyncMock):
            await service._update_players_list(mock_bot, poll_id)

        mock_bot.edit_message_text.assert_not_called()
        assert service._update_tasks[poll_id] is None


@pytest.mark.asyncio
class TestClosePoll:
    """Тесты для функции close_poll."""

    async def test_close_poll_no_active_polls(self, test_db: DB, mock_bot):
        """Тест закрытия опроса при отсутствии активных опросов."""
        service = PollService(test_db)

        await service.close_poll(mock_bot, "test_poll_id")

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        await service.close_poll(mock_bot, poll_id)

        mock_bot.stop_poll.assert_called_once()
        mock_bot.send_message.assert_called_once()
        mock_bot.delete_message.assert_called_once()
        # Проверяем, что send_message вызван с reply_to_message_id
        call_args = mock_bot.send_message.call_args
        assert call_args.kwargs["reply_to_message_id"] == 123
        assert not service.has_poll(poll_id)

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        await service.close_poll(mock_bot, poll_id)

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
        save_poll_template(
            test_db,
            {
                "name": "test_poll_id",
                "message": "Текст",
                "cost": 100,
            }
        )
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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        with patch.object(service, "_send_admin_report", new_callable=AsyncMock):
            await service.close_poll(mock_bot, poll_id)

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
    """Тесты для _process_payment_deduction (списание за платный зал)."""

    async def test_poll_not_in_config_skips_deduction(self, mock_bot, test_db: DB):
        """Если опрос не в конфиге шаблонов — списание не выполняется."""
        service = PollService(test_db)
        roster = _build_roster(test_db, [VoterInfo(id=1, name="@user1")])
        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            await service._process_payment_deduction(
                mock_bot, "Несуществующий опрос", roster
            )
        mock_report.assert_not_called()
        # Баланс не должен меняться (игрок мог не быть в БД)
        assert db2.get_player_balance(test_db, 1) == Failure(NotFound("player", 1))

    async def test_free_poll_skips_deduction(self, mock_bot, test_db: DB):
        """Если cost=0 — списание не выполняется."""
        save_poll_template(
            test_db,
            {
                "name": "Бесплатный зал",
                "message": "Текст",
                "cost": 0,
            }
        )
        service = PollService(test_db)
        roster = _build_roster(test_db, [VoterInfo(id=2, name="@user2")])
        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            await service._process_payment_deduction(mock_bot, "Бесплатный зал", roster)
        mock_report.assert_not_called()
        assert db2.get_player_balance(test_db, 2) == Failure(NotFound("player", 2))

    async def test_deducts_from_integer_balance(self, mock_bot, test_db: DB):
        """В отчёт попадают числовые остатки до и после разового списания."""
        save_poll_template(
            test_db,
            {
                "name": "Платный зал",
                "message": "Текст",
                "cost": 150,
            }
        )
        db2.ensure_player(test_db, 2, "user2").unwrap()
        db2.update_player_balance(test_db, 2, 500).unwrap()
        service = PollService(test_db)
        roster = _build_roster(test_db, [VoterInfo(id=2, name="@user2")])
        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            await service._process_payment_deduction(mock_bot, "Платный зал", roster)
        assert db2.get_player_balance(test_db, 2) == Success(350)
        mock_report.assert_called_once()
        # _send_admin_report(bot, poll_name, cost, charged_players, subscribed_players)
        _, _, _, charged, _ = mock_report.call_args[0]
        assert len(charged) == 1
        assert charged[0]["old_balance"] == 500
        assert charged[0]["new_balance"] == 350

    async def test_skips_subscribers(self, mock_bot, test_db: DB):
        """Игроки из списка подписчиков не списываются."""
        save_poll_template(
            test_db,
            {
                "name": "Зал с подпиской",
                "message": "Текст",
                "cost": 100,
            }
        )
        db2.ensure_player(test_db, 10, "sub_user").unwrap()
        db2.update_player_balance(test_db, 10, 200).unwrap()
        service = PollService(test_db)
        roster = _build_roster(test_db, [VoterInfo(id=10, name="@sub_user")], subs=[10])
        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            await service._process_payment_deduction(
                mock_bot, "Зал с подпиской", roster
            )
        assert db2.get_player_balance(test_db, 10) == Success(200)
        _, _, _, charged, subscribed_names = mock_report.call_args[0]
        assert charged == []
        assert any("@sub_user" in name for name in subscribed_names)

    async def test_new_player_starts_with_confirmed_zero(self, mock_bot, test_db: DB):
        # У нового игрока после ensure_player настоящий нулевой баланс. Отказ
        # чтения не должен имитировать этот сценарий и разрешать списание.
        save_poll_template(
            test_db,
            {
                "name": "Зал нового игрока",
                "message": "Текст",
                "cost": 50,
            }
        )
        service = PollService(test_db)
        roster = _build_roster(test_db, [VoterInfo(id=99, name="@new_user")])
        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            await service._process_payment_deduction(
                mock_bot, "Зал нового игрока", roster
            )
        mock_report.assert_called_once()
        _, _, _, charged, _ = mock_report.call_args[0]
        assert len(charged) == 1
        assert charged[0]["old_balance"] == 0
        assert charged[0]["new_balance"] == -50

    async def test_skips_booked_players_without_charge(self, mock_bot, test_db: DB):
        """Игроки в листе ожидания не должны списываться автоматически."""
        save_poll_template(
            test_db,
            {
                "name": "Платный зал с перебором",
                "message": "Текст",
                "cost": 150,
            }
        )
        booked_id = MAX_PLAYERS + RESERVE_PLAYERS + 100
        db2.ensure_player(test_db, 1, "user1").unwrap()
        db2.ensure_player(test_db, booked_id, f"user{booked_id}").unwrap()
        db2.update_player_balance(test_db, 1, 500).unwrap()
        db2.update_player_balance(test_db, booked_id, 400).unwrap()

        service = PollService(test_db)
        yes_voters = [
            VoterInfo(id=i, name=f"@user{i}")
            for i in range(1, MAX_PLAYERS + RESERVE_PLAYERS + 1)
        ]
        yes_voters.append(VoterInfo(id=booked_id, name=f"@user{booked_id}"))
        roster = _build_roster(test_db, yes_voters)

        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            finance_rows = await service._process_payment_deduction(
                mock_bot, "Платный зал с перебором", roster
            )

        assert db2.get_player_balance(test_db, 1) == Success(350)
        assert db2.get_player_balance(test_db, booked_id) == Success(400)

        booked_row = next(row for row in finance_rows if row["player_id"] == booked_id)
        assert booked_row["charged_amount"] == 0
        assert booked_row["charge_source"] == "none"
        assert booked_row["balance_before"] is None
        assert booked_row["balance_after"] is None
        mock_report.assert_called_once()

    async def test_guest_first_four_games_are_free(self, mock_bot, test_db: DB):
        save_poll_template(
            test_db,
            {
                "name": "Платный гостевой зал",
                "message": "Текст",
                "cost": 150,
            }
        )
        db2.ensure_player(test_db, 200, "guest").unwrap()
        db2.update_player_balance(test_db, 200, 500).unwrap()

        service = PollService(test_db)
        roster = _build_roster(
            test_db,
            [VoterInfo(id=200, name="@guest", is_guest=True)],
            now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
        )

        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            finance_rows = await service._process_payment_deduction(
                mock_bot, "Платный гостевой зал", roster
            )

        assert db2.get_player_balance(test_db, 200) == Success(500)
        guest_row = next(row for row in finance_rows if row["player_id"] == 200)
        assert guest_row["is_guest"] is True
        assert guest_row["guest_free_reason"] == "first_games"
        assert guest_row["charged_amount"] == 0
        mock_report.assert_not_called()

    async def test_guest_filling_min_players_is_free_after_four_games(
        self, mock_bot, test_db: DB
    ):
        save_poll_template(
            test_db,
            {
                "name": "Платный добор",
                "message": "Текст",
                "cost": 150,
            }
        )
        db2.ensure_player(test_db, 201, "guest201").unwrap()
        db2.update_player_balance(test_db, 201, 500).unwrap()
        for game_index in range(4):
            create_game(
                test_db,
                poll_id=f"guest201-{game_index}",
                kind="regular",
                status="open",
                poll_template_id=1,
                poll_name_snapshot="Платный добор",
                question_snapshot="Играем?",
                chat_id=1,
                poll_message_id=game_index + 1,
                opened_at="2026-03-01T10:00:00+00:00",
            )
            close_game(
                test_db,
                f"guest201-{game_index}",
                closed_at="2026-03-01T12:00:00+00:00",
                final_message_id=100 + game_index,
            )
            save_game_participants(
                test_db,
                f"guest201-{game_index}",
                [
                    {
                        "player_id": 201,
                        "roster_bucket": "main",
                        "sort_order": 1,
                        "is_guest": True,
                        "guest_free_reason": "first_games",
                    }
                ],
            )

        service = PollService(test_db)
        roster = _build_roster(
            test_db,
            [VoterInfo(id=201, name="@guest201", is_guest=True)],
            now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
        )

        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            finance_rows = await service._process_payment_deduction(
                mock_bot, "Платный добор", roster
            )

        assert db2.get_player_balance(test_db, 201) == Success(500)
        guest_row = next(row for row in finance_rows if row["player_id"] == 201)
        assert guest_row["guest_free_reason"] == "fill_min_players"
        mock_report.assert_not_called()

    async def test_guest_after_four_games_outside_min_players_is_charged(
        self, mock_bot, test_db: DB
    ):
        save_poll_template(
            test_db,
            {
                "name": "Платный полный зал",
                "message": "Текст",
                "cost": 150,
            }
        )
        db2.ensure_player(test_db, 202, "guest202").unwrap()
        db2.update_player_balance(test_db, 202, 500).unwrap()
        for game_index in range(4):
            create_game(
                test_db,
                poll_id=f"guest202-{game_index}",
                kind="regular",
                status="open",
                poll_template_id=1,
                poll_name_snapshot="Платный полный зал",
                question_snapshot="Играем?",
                chat_id=1,
                poll_message_id=game_index + 1,
                opened_at="2026-03-01T10:00:00+00:00",
            )
            close_game(
                test_db,
                f"guest202-{game_index}",
                closed_at="2026-03-01T12:00:00+00:00",
                final_message_id=100 + game_index,
            )
            save_game_participants(
                test_db,
                f"guest202-{game_index}",
                [
                    {
                        "player_id": 202,
                        "roster_bucket": "main",
                        "sort_order": 1,
                        "is_guest": True,
                    }
                ],
            )

        service = PollService(test_db)
        voters = [
            VoterInfo(id=i, name=f"@member{i}") for i in range(1, MIN_PLAYERS + 1)
        ]
        voters.append(VoterInfo(id=202, name="@guest202", is_guest=True))
        roster = _build_roster(
            test_db,
            voters,
            now=datetime.fromisoformat("2026-04-02T06:00:00+00:00"),
        )

        with patch.object(
            service, "_send_admin_report", new_callable=AsyncMock
        ) as mock_report:
            finance_rows = await service._process_payment_deduction(
                mock_bot, "Платный полный зал", roster
            )

        assert db2.get_player_balance(test_db, 202) == Success(350)
        guest_row = next(row for row in finance_rows if row["player_id"] == 202)
        assert guest_row["guest_free_reason"] == "none"
        assert guest_row["charged_amount"] == 150
        mock_report.assert_called_once()


def test_refresh_restored_regular_polls_schedules_only_regular_with_info_msg(
    test_db: DB,
):
    """После рестарта перерисовка должна планироваться только для regular poll с info-msg."""
    service = PollService(test_db)
    service._poll_data["regular"] = PollData(
        kind="regular",
        chat_id=1,
        poll_msg_id=2,
        info_msg_id=3,
        yes_voters=[],
        subs=[],
    )
    service._poll_data["monthly"] = PollData(
        kind="monthly_subscription",
        chat_id=1,
        poll_msg_id=2,
        info_msg_id=3,
        yes_voters=[],
        subs=[],
    )
    service._poll_data["no_info"] = PollData(
        kind="regular",
        chat_id=1,
        poll_msg_id=2,
        info_msg_id=None,
        yes_voters=[],
        subs=[],
    )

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        await service.close_poll(mock_bot, poll_id)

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        await service.close_poll(mock_bot, poll_id)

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        with (
            patch("src.services.poll_service.PAYMENT_NAME", "Rakhma"),
            patch("src.services.poll_service.PAYMENT_BANK", "TСберk"),
            patch("src.services.poll_service.PAYMENT_PHONE", "+79990000000"),
        ):
            await service.close_poll(mock_bot, poll_id)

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
        save_poll_template(
            test_db,
            {
                "name": poll_name,
                "message": "Текст",
                "cost": 150,
            }
        )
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
        service._update_tasks[poll_name] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        with patch.object(service, "_send_admin_report", new_callable=AsyncMock):
            await service.close_poll(mock_bot, poll_name)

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
        service._update_tasks[poll_id] = None

        mock_bot.stop_poll = AsyncMock()
        mock_bot.send_message = AsyncMock()
        mock_bot.delete_message = AsyncMock()

        with (
            patch("src.services.poll_service.PAYMENT_NAME", "<Rakhma&Co>"),
            patch("src.services.poll_service.PAYMENT_BANK", '"Best<Bank>"'),
            patch("src.services.poll_service.PAYMENT_PHONE", "+7<999>&000"),
        ):
            await service.close_poll(mock_bot, poll_id)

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
