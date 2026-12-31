"""Эталоны порядка игроков и текста, проверенные и на снимке 2.5."""

from datetime import UTC, datetime

import pytest

from src import db2, poll
from src.poll import PollData, VoterInfo, build_regular_poll_roster
from src.services import PollService, poll_service

LEGEND = (
    "\n\n⭐️ \N{EM DASH} абонемент\n🏐 \N{EM DASH} донат на мяч\n🙋 \N{EM DASH} гость"
)


@pytest.fixture
def service(test_db: db2.DB, monkeypatch: pytest.MonkeyPatch) -> PollService:
    # С маленькими лимитами видна каждая граница. Фиксируем их независимо
    # от настроек группы и не используем код разбиения для расчёта ожиданий.
    monkeypatch.setattr(poll, "MAX_PLAYERS", 2)
    monkeypatch.setattr(poll, "RESERVE_PLAYERS", 1)
    monkeypatch.setattr(poll_service, "MIN_PLAYERS", 2)
    return PollService(test_db)


def test_priority_buckets_and_exact_messages(
    test_db: db2.DB, service: PollService
) -> None:
    # Имена и донат изменились после голосования. Флаг гостя в профиле,
    # наоборот, не должен пересматривать статус, зафиксированный в голосе.
    test_db.conn.executescript("""
        INSERT INTO players(id, name, fullname, ball_donate, is_guest, balance) VALUES
            (1, 'Мадя', 'Мадя & Ко', 0, 1, 500),
            (2, 'karina', 'Карина <К>', 1, 0, 300),
            (3, 'late_user', NULL, 0, 0, 250),
            (4, NULL, 'Гость', 0, 0, -75);
    """)
    data = PollData(
        chat_id=-101,
        poll_msg_id=7,
        opened_at="2026-04-01T16:00:00+00:00",
        subs=[2, 3, 4],
        yes_voters=[
            VoterInfo(id=4, name="Старое имя", update_id=1, is_guest=True),
            VoterInfo(id=1, name="⭐️ 🏐 @old", update_id=2),
            VoterInfo(
                id=3, name="Поздно", update_id=3, voted_at="2026-04-02T06:00:01Z"
            ),
            VoterInfo(
                id=2, name="Карина", update_id=4, voted_at="2026-04-02T06:00:00Z"
            ),
        ],
    )
    original = data.model_copy(deep=True)
    # Ровно 14 часов включаются в приоритет, секундой позже остаётся лишь
    # звезда. Гость с абонементом и первым update_id всё равно после группы.
    roster = build_regular_poll_roster(
        test_db, data, datetime(2026, 4, 2, 8, tzinfo=UTC)
    )
    assert data == original
    assert [
        (e.player_id, e.roster_bucket, e.sort_order, e.has_subscription_priority)
        for e in roster.entries
    ] == [
        (2, "main", 1, True),
        (1, "main", 2, False),
        (3, "reserve", 3, False),
        (4, "booked", 4, True),
    ]
    assert roster.entries[0].has_ball_donate is True
    assert roster.entries[1].voted_at == "2026-04-01T16:00:00+00:00"
    assert (
        service._build_live_roster_text(roster)
        == (
            "✅ <b>Список игроков:</b>\n"
            "1) ⭐️🏐 Карина &lt;К&gt; (@karina)\n"
            '2) <a href="tg://user?id=1">Мадя &amp; Ко</a>\n\n'
            "🕗 <b>Запасные игроки:</b>\n1) ⭐️ @late_user\n\n"
            '🎫 <b>Лист ожидания:</b>\n1) <a href="tg://user?id=4">🙋 ⭐️ Гость</a>'
        )
        + LEGEND
    )

    # После построения состава могли пройти платежи. Для списанных игроков
    # берём итог именно этого списания (включая 0), для остальных свежий баланс.
    test_db.conn.execute("UPDATE players SET balance = 350 WHERE id = 2")
    assert (
        service._build_final_roster_text(
            roster,
            [
                {
                    "player_id": 1,
                    "roster_bucket": "main",
                    "sort_order": 2,
                    "balance_after": 0,
                },
                {
                    "player_id": 2,
                    "roster_bucket": "main",
                    "sort_order": 1,
                    "balance_after": None,
                },
                {
                    "player_id": 3,
                    "roster_bucket": "reserve",
                    "sort_order": 3,
                    "balance_after": 100,
                },
            ],
        )
        == (
            "📊 <b>Голосование завершено</b> ✅\n\n"
            "<b>Основной состав (2):</b>\n"
            "1) ⭐️🏐 Карина &lt;К&gt; (@karina) (350₽)\n"
            '2) <a href="tg://user?id=1">Мадя &amp; Ко</a> (0₽)\n\n'
            "🕗 <b>Запасные (1):</b>\n1) ⭐️ @late_user (100₽)\n\n"
            '🎫 <b>Лист ожидания (1):</b>\n1) <a href="tg://user?id=4">🙋 ⭐️ Гость</a> (-75₽)\n\n'
            "⚠️ <b>Превышен лимит игроков!</b>\n"
            "Игроков в листе ожидания просим остаться дома и не нарушать правила."
        )
        + LEGEND
    )


def test_guest_release_uses_moscow_day_and_leaves_main_seats_empty(
    test_db: db2.DB, service: PollService
) -> None:
    # В UTC ещё март, в Москве уже 1 апреля. До 09:00 МСК 2 апреля
    # первая гостья попадает в резерв, вторая в ожидание даже при пустом месте.
    data = PollData(
        chat_id=-101,
        poll_msg_id=7,
        opened_at="2026-03-31T22:00:00Z",
        yes_voters=[
            VoterInfo(id=3, name="Третья", update_id=1, is_guest=True),
            VoterInfo(id=2, name="Вторая", update_id=2, is_guest=True),
            VoterInfo(id=1, name="Первая", update_id=3),
        ],
    )
    before = build_regular_poll_roster(
        test_db, data, datetime(2026, 4, 2, 5, 59, 59, tzinfo=UTC)
    )
    after = build_regular_poll_roster(
        test_db, data, datetime(2026, 4, 2, 6, tzinfo=UTC)
    )
    assert [(e.player_id, e.roster_bucket, e.sort_order) for e in before.entries] == [
        (1, "main", 1),
        (3, "reserve", 3),
        (2, "booked", 4),
    ]
    assert [(e.player_id, e.roster_bucket, e.sort_order) for e in after.entries] == [
        (1, "main", 1),
        (3, "main", 2),
        (2, "reserve", 3),
    ]
    assert (
        service._build_live_roster_text(after)
        == (
            "✅ <b>Список игроков:</b>\n1) Первая\n2) 🙋 Третья\n\n"
            "🕗 <b>Запасные игроки:</b>\n1) 🙋 Вторая"
        )
        + LEGEND
    )


def test_equal_updates_use_vote_time_then_id(test_db: db2.DB) -> None:
    # Порядок входного массива намеренно обратный. Раннее время не может
    # опередить меньший update_id, а при совпадении времени решает ID игрока.
    voters = [
        VoterInfo(id=1, name="A", update_id=2, voted_at="2026-04-01T15:00:01Z"),
        VoterInfo(id=3, name="B", update_id=2, voted_at="2026-04-01T18:00:00+03:00"),
        VoterInfo(id=2, name="C", update_id=2, voted_at="2026-04-01T15:00:00Z"),
        VoterInfo(id=4, name="D", update_id=1, voted_at="2026-04-01T16:00:00Z"),
    ]
    roster = build_regular_poll_roster(
        test_db, PollData(chat_id=1, poll_msg_id=7, yes_voters=voters)
    )
    assert [entry.player_id for entry in roster.entries] == [4, 2, 3, 1]


def test_empty_poll_and_legacy_voter_without_profile(
    test_db: db2.DB, service: PollService
) -> None:
    # Только пустой финальный список обходится без легенды. У старого голоса
    # без профиля убираем устаревшие значки и экранируем имя без ссылки по ID.
    data = PollData(chat_id=1, poll_msg_id=7)
    empty = build_regular_poll_roster(test_db, data)
    assert service._build_live_roster_text(empty) == "⏳ Идёт сбор голосов..." + LEGEND
    assert (
        service._build_final_roster_text(empty, [])
        == "📊 <b>Голосование завершено</b>\n\nНикто не записался."
    )
    data.yes_voters = [VoterInfo(id=11, name="🙋 ⭐️ 🏐 <А&Б>")]
    roster = build_regular_poll_roster(test_db, data)
    assert (
        service._build_live_roster_text(roster)
        == (
            "⏳ <b>Идёт сбор голосов:</b> 1/2\n\n<b>Проголосовали:</b>\n1) &lt;А&amp;Б&gt;"
        )
        + LEGEND
    )
    assert (
        service._build_final_roster_text(roster, [])
        == (
            "📊 <b>Голосование завершено:</b> 1/2\n\n<b>Записались:</b>\n"
            "1) &lt;А&amp;Б&gt; (0₽)\n\n⚠️ <b>Не хватает игроков!</b>"
        )
        + LEGEND
    )
