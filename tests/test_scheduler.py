"""Тесты для модуля scheduler."""

import asyncio
from datetime import UTC, datetime
from inspect import iscoroutinefunction
from threading import get_ident
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from src.db import cleanup_old_backups, close_game, create_game
from src.db2 import DB, get_poll_templates, insert_player, save_poll_template
from src.scheduler import (
    MONTHLY_MISFIRE_GRACE_SECONDS,
    create_close_poll_job,
    create_poll_job,
    refresh_scheduler,
    setup_scheduler,
)
from src.services import BotStateService, PollService
from src.types import PollOpenResult, PollTemplate
from tests.poll_templates import make_poll_template


class FixedDatetime(datetime):
    fixed_now_utc = datetime(2026, 4, 28, 12, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.fixed_now_utc.replace(tzinfo=None)
        return cls.fixed_now_utc.astimezone(tz)


def _paid_monthly_poll_templates() -> list[PollTemplate]:
    return [
        make_poll_template(
            "Понедельник",
            1,
            open_day="sun",
            game_day="mon",
            game_hour_utc=16,
            cost_per_game=1500,
        ),
        make_poll_template(
            "Пятница",
            2,
            open_day="thu",
            game_day="fri",
            game_hour_utc=16,
            cost_per_game=1500,
        ),
    ]


def _create_open_monthly_game(
    db: DB, opened_at: str = "2026-04-27T19:00:00+00:00"
) -> None:
    create_game(
        db,
        poll_id="monthly-test",
        kind="monthly_subscription",
        status="open",
        poll_template_id=None,
        poll_name_snapshot="monthly_subscription",
        question_snapshot="Абонемент?",
        chat_id=-1001234567890,
        poll_message_id=20,
        opened_at=opened_at,
        options=["Пятница", "Смотреть результат"],
        option_poll_names=["Пятница", None],
        target_month_snapshot="2026-05",
    )


@pytest.mark.asyncio
class TestCreatePollJob:
    """Тесты для функции create_poll_job."""

    async def test_create_poll_job_calls_open_regular_poll(self, test_db: DB):
        """Тест создания задачи отправки опроса."""
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        poll_service.open_regular_poll = AsyncMock(
            return_value=PollOpenResult(-1001234567890, "regular")
        )

        job = create_poll_job(
            bot,
            bot_state_service,
            poll_service,
            db=test_db,
            poll_template_id=7,
        )

        await job()

        poll_service.open_regular_poll.assert_called_once_with(
            bot,
            -1001234567890,
            7,
            True,
        )

    @pytest.mark.parametrize(
        ("game_day", "game_hour", "skip", "expected_open"),
        [
            ("mon", 16, ("2026-04-27", None), False),
            ("mon", 16, ("2026-04-27", 1), False),
            ("mon", 16, ("2026-04-27", 2), True),
            ("mon", 16, ("2026-04-26", None), True),
            ("sun", 22, ("2026-04-27", 1), False),
            ("*", 9, ("2026-04-27", None), False),
            ("*", 16, ("2026-04-26", 1), False),
        ],
    )
    async def test_regular_job_checks_game_date_at_opening(
        self, test_db: DB, monkeypatch, game_day, game_hour, skip, expected_open
    ):
        monkeypatch.setattr(
            FixedDatetime, "fixed_now_utc", datetime(2026, 4, 26, 10, tzinfo=ZoneInfo("UTC"))
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)
        template = _paid_monthly_poll_templates()[0]
        template.update(game_day=game_day, game_hour_utc=game_hour)
        service = PollService(test_db)
        service.open_regular_poll = AsyncMock(return_value=PollOpenResult(-123, "regular"))
        scheduler = AsyncIOScheduler(timezone="UTC")
        with (
            patch("src.scheduler.get_poll_templates", return_value=[template]),
            patch("src.scheduler.get_game_skips", return_value=[]) as skips,
        ):
            state = BotStateService(test_db, default_chat_id=-123)
            setup_scheduler(scheduler, MagicMock(), state, service, db=test_db)
            job = scheduler.get_job("poll_open_1")
            skips.return_value = [skip]
            await job.func()
            assert service.open_regular_poll.await_count == int(expected_open)

            skips.return_value = []
            await job.func()
            assert service.open_regular_poll.await_count == int(expected_open) + 1

    async def test_create_poll_job_updates_chat_id_on_migration(self, test_db: DB):
        """Тест обновления chat_id при миграции группы."""
        bot = MagicMock()
        new_chat_id = -1009876543210

        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        poll_service.open_regular_poll = AsyncMock(return_value=PollOpenResult(new_chat_id))

        job = create_poll_job(
            bot,
            bot_state_service,
            poll_service,
            db=test_db,
            poll_template_id=7,
        )

        await job()

        assert bot_state_service.get_chat_id() == new_chat_id

    async def test_create_monthly_poll_job_calls_service(self, test_db: DB):
        """Месячный poll job должен использовать тот же сервисный путь открытия."""
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)
        poll_service.open_monthly_subscription_poll = AsyncMock(
            return_value=-1001234567890
        )

        job = create_poll_job(
            bot,
            bot_state_service,
            poll_service,
            db=test_db,
            monthly=True,
        )

        await job()

        poll_service.open_monthly_subscription_poll.assert_called_once_with(
            bot,
            -1001234567890,
            True,
        )


@pytest.mark.asyncio
class TestCreateClosePollJob:
    """Тесты для функции create_close_poll_job."""

    async def test_create_close_poll_job_calls_close_poll(self, test_db: DB):
        """Тест создания задачи закрытия опроса."""
        bot = MagicMock()
        poll_service = PollService(test_db)

        # Мокаем метод close_poll
        poll_service.close_poll = AsyncMock()

        with patch(
            "src.scheduler.get_open_game_by_template_id",
            return_value={"poll_id": "test_poll_id"},
        ):
            job = create_close_poll_job(
                bot, poll_service, poll_template_id=1, db=test_db
            )

            await job()

        poll_service.close_poll.assert_called_once()
        assert poll_service.close_poll.call_args[0][1] == "test_poll_id"


@pytest.fixture
def subscription_scheduler(test_db: DB, mock_bot: MagicMock) -> AsyncIOScheduler:
    # Один игрок подписан на оба зала. Удаление по игроку вместо тарифа зала
    # ошибочно лишило бы его и бесплатной подписки.
    insert_player(test_db, 101).unwrap()
    for template in (
        make_poll_template("Платный", 1, cost=150, subs=(101,)),
        make_poll_template("Бесплатный", 2, cost=0, subs=(101,)),
    ):
        save_poll_template(test_db, template).unwrap()

    scheduler = AsyncIOScheduler(timezone="UTC")
    setup_scheduler(
        scheduler,
        mock_bot,
        BotStateService(test_db, default_chat_id=-123),
        PollService(test_db),
        db=test_db,
    )
    return scheduler


class TestSetupScheduler:
    """Тесты для функции setup_scheduler."""

    def test_only_backup_cleanup_can_run_in_worker_thread(
        self, test_db: DB, subscription_scheduler: AsyncIOScheduler
    ) -> None:
        # AsyncIOScheduler отправляет обычные функции в пул потоков. Там можно
        # удалять файлы по пути, но нельзя использовать общее соединение SQLite.
        backup = subscription_scheduler.get_job("backup_cleanup")
        assert backup is not None
        assert backup.func is cleanup_old_backups
        assert backup.args == (test_db.path,)
        assert backup.kwargs == {}
        for job in subscription_scheduler.get_jobs():
            if job.id != "backup_cleanup":
                assert iscoroutinefunction(job.func), job.id

    @pytest.mark.asyncio
    async def test_monthly_clear_runs_in_event_loop_and_keeps_free_subscriptions(
        self, test_db: DB, subscription_scheduler: AsyncIOScheduler, mock_bot: MagicMock
    ) -> None:
        # Запускаем через сам APScheduler: прямой await не проверил бы выбор
        # исполнителя. Остальные задачи не должны зависеть от времени запуска теста.
        scheduler = subscription_scheduler
        for job in scheduler.get_jobs():
            if job.id != "monthly_subs_clear":
                scheduler.remove_job(job.id)
        scheduler.reschedule_job("monthly_subs_clear", "date")
        done = asyncio.get_running_loop().create_future()
        scheduler.add_listener(done.set_result, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)

        # Смотрим на поток SQL, а не обработчика завершения задачи: результат
        # из пула потоков тоже вернулся бы в event loop.
        sql_threads: set[int] = set()
        test_db.conn.set_trace_callback(lambda _: sql_threads.add(get_ident()))
        scheduler.start()
        try:
            event = await asyncio.wait_for(done, timeout=5)
        finally:
            scheduler.shutdown()
            test_db.conn.set_trace_callback(None)

        assert event.exception is None
        assert sql_threads == {get_ident()}
        assert mock_bot.mock_calls == []
        templates = get_poll_templates(test_db).unwrap()
        assert {poll["name"]: poll["subs"] for poll in templates} == {
            "Платный": [],
            "Бесплатный": [101],
        }

    @pytest.mark.asyncio
    async def test_monthly_clear_reports_storage_failure(
        self, test_db: DB, subscription_scheduler: AsyncIOScheduler
    ) -> None:
        # SQLite запрещает запись. Возвращённый из задачи Failure планировщик
        # принял бы за успешный результат, поэтому нужна именно ошибка задачи.
        job = subscription_scheduler.get_job("monthly_subs_clear")
        assert job is not None
        test_db.conn.execute("PRAGMA query_only = ON")
        with pytest.raises(RuntimeError, match="очистке подписок.*StorageFailure"):
            await job.func()

    @pytest.mark.asyncio
    async def test_monthly_clear_rejects_missing_result(
        self, subscription_scheduler: AsyncIOScheduler
    ) -> None:
        # Старый адаптер мог не вернуть ничего. Такой ответ нельзя принять
        # за Success(None), иначе планировщик скроет пропущенную очистку.
        job = subscription_scheduler.get_job("monthly_subs_clear")
        assert job is not None
        with (
            patch("src.scheduler.clear_paid_poll_subscriptions", return_value=None),
            pytest.raises(TypeError, match="результат очистки подписок: None"),
        ):
            await job.func()

    @pytest.mark.parametrize(
        ("skips", "expected_day"),
        [
            ([("2026-04-28", 1)], 24),
            ([("2026-04-28", 2)], 28),
            ([("2026-04-28", None), ("2026-04-24", 2)], 21),
        ],
    )
    def test_monthly_jobs_follow_last_unskipped_paid_game(
        self, test_db: DB, monkeypatch, skips, expected_day
    ):
        monkeypatch.setattr(
            FixedDatetime, "fixed_now_utc", datetime(2026, 4, 1, tzinfo=ZoneInfo("UTC"))
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)
        templates = _paid_monthly_poll_templates()
        templates[0]["game_hour_utc"] = 22  # Понедельник UTC — вторник в Москве.
        scheduler = AsyncIOScheduler(timezone="UTC")
        with (
            patch("src.scheduler.get_poll_templates", return_value=templates),
            patch("src.scheduler.get_game_skips", return_value=skips),
        ):
            setup_scheduler(
                scheduler, MagicMock(), MagicMock(), PollService(test_db), db=test_db
            )

        for name, day, hour, minute in [
            ("clear", expected_day, 18, 59),
            ("open", expected_day, 19, 0),
            ("reminder", expected_day + 1, 15, 0),
            ("close", expected_day + 1, 19, 0),
        ]:
            job = scheduler.get_job(f"monthly_subs_{name}")
            assert job.trigger.run_date == datetime(
                2026, 4, day, hour, minute, tzinfo=ZoneInfo("UTC")
            )

    @pytest.mark.asyncio
    async def test_skip_does_not_cancel_active_poll_jobs(
        self, test_db: DB, monkeypatch
    ):
        _create_open_monthly_game(test_db)
        monkeypatch.setattr(
            FixedDatetime, "fixed_now_utc", datetime(2026, 4, 28, 12, tzinfo=ZoneInfo("UTC"))
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot.send_message = AsyncMock()
        state = BotStateService(test_db, default_chat_id=-123)
        service = PollService(test_db)
        service.close_poll = AsyncMock()
        template = _paid_monthly_poll_templates()[0]
        template["game_day"] = "tue"
        with (
            patch("src.scheduler.get_game_skips", return_value=[("2026-04-28", None)]),
            patch("src.scheduler.get_poll_templates", return_value=[template]),
            patch(
                "src.scheduler.get_open_game_by_template_id",
                return_value={"poll_id": "regular"},
            ),
        ):
            setup_scheduler(scheduler, bot, state, service, db=test_db)
            await scheduler.get_job("monthly_subs_reminder").func()
            await scheduler.get_job("monthly_subs_close").func()
            await scheduler.get_job("poll_close_1").func()

        bot.send_message.assert_awaited_once()
        service.close_poll.assert_any_await(bot, "monthly-test")
        service.close_poll.assert_any_await(bot, "regular")

    def test_setup_scheduler_with_valid_templates(self, test_db: DB):
        """Тест настройки планировщика с шаблонами из БД."""
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        test_polls = [make_poll_template("test_poll", 7, game_hour_utc=10, cost=0)]

        with patch("src.scheduler.get_poll_templates", return_value=test_polls):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

            # Открытие, закрытие, очистка бэкапов и monthly reconciliation.
            jobs = scheduler.get_jobs()
            assert len(jobs) == 4
            # ID зала не совпадает с позицией в списке. Обе задачи должны
            # ссылаться на реальный ID, иначе обновление затронет другой зал.
            assert {"poll_open_7", "poll_close_7"} <= {job.id for job in jobs}
            assert "Абонемент (сверка расписания)" in {job.name for job in jobs}

    def test_setup_scheduler_skips_disabled_templates(self, test_db: DB):
        """Планировщик не должен создавать jobs для выключенных шаблонов."""
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        test_polls = [
            make_poll_template(
                "enabled_poll", 1, game_day="mon", game_hour_utc=12, cost=0
            ),
            # Единственный зал с платным входом выключен. Он не должен
            # запустить ни регулярные задачи, ни месячное голосование.
            make_poll_template(
                "disabled_poll",
                2,
                open_day="tue",
                game_day="tue",
                game_hour_utc=12,
                enabled=0,
                cost_per_game=1500,
            ),
        ]

        with patch("src.scheduler.get_poll_templates", return_value=test_polls):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        jobs = scheduler.get_jobs()
        assert len(jobs) == 4
        job_names = {job.name for job in jobs}
        assert "enabled_poll (открытие)" in job_names
        assert "enabled_poll (закрытие)" in job_names
        assert "disabled_poll (открытие)" not in job_names
        assert "disabled_poll (закрытие)" not in job_names
        assert "Бэкапы (очистка)" in job_names

    def test_setup_scheduler_with_empty_db(self, test_db: DB):
        """Тест настройки планировщика при отсутствии опросов в БД."""
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        with patch("src.scheduler.get_poll_templates", return_value=[]):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

            jobs = scheduler.get_jobs()
            assert len(jobs) == 2
            assert {job.name for job in jobs} == {
                "Бэкапы (очистка)",
                "Абонемент (сверка расписания)",
            }

    @pytest.mark.asyncio
    async def test_monthly_close_schedules_next_cycle_without_restart(
        self, monkeypatch: pytest.MonkeyPatch, test_db: DB
    ):
        """Закрытие monthly poll сразу планирует опрос на следующий месяц."""
        FixedDatetime.fixed_now_utc = datetime(
            2026, 7, 30, 12, 0, tzinfo=UTC
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)

        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.start(paused=True)
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)
        poll_service.open_monthly_subscription_poll = AsyncMock(
            return_value=-1001234567890
        )

        async def close_monthly_poll(_bot, poll_id: str) -> None:
            close_game(test_db, poll_id, closed_at="2026-08-01T19:00:00+00:00")

        poll_service.close_poll = AsyncMock(side_effect=close_monthly_poll)

        with patch(
            "src.scheduler.get_poll_templates",
            return_value=_paid_monthly_poll_templates(),
        ):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

            first_open_job = scheduler.get_job("monthly_subs_open")
            assert first_open_job is not None
            assert first_open_job.trigger.run_date == datetime(
                2026, 7, 31, 19, 0, tzinfo=ZoneInfo("UTC")
            )
            assert (
                first_open_job.misfire_grace_time
                == MONTHLY_MISFIRE_GRACE_SECONDS
            )

            await first_open_job.func()
            poll_service.open_monthly_subscription_poll.assert_awaited_once_with(
                bot,
                -1001234567890,
                True,
                "2026-08",
            )

            create_game(
                test_db,
                poll_id="monthly-august",
                kind="monthly_subscription",
                status="open",
                poll_template_id=None,
                poll_name_snapshot="monthly_subscription",
                question_snapshot="Абонемент на 2026-08.",
                chat_id=-1001234567890,
                poll_message_id=20,
                opened_at="2026-07-31T19:00:00+00:00",
                target_month_snapshot="2026-08",
            )
            first_close_job = scheduler.get_job("monthly_subs_close")
            assert first_close_job is not None

            FixedDatetime.fixed_now_utc = datetime(
                2026, 8, 1, 19, 0, tzinfo=UTC
            )
            await first_close_job.func()

            next_open_job = scheduler.get_job("monthly_subs_open")
            assert next_open_job is not None
            assert next_open_job.trigger.run_date == datetime(
                2026, 8, 31, 19, 0, tzinfo=ZoneInfo("UTC")
            )
            assert (
                next_open_job.misfire_grace_time
                == MONTHLY_MISFIRE_GRACE_SECONDS
            )

            await next_open_job.func()
            poll_service.open_monthly_subscription_poll.assert_awaited_with(
                bot,
                -1001234567890,
                True,
                "2026-09",
            )

        scheduler.shutdown()

    def test_setup_scheduler_restores_active_monthly_jobs_before_reminder(
        self, monkeypatch: pytest.MonkeyPatch, test_db: DB
    ):
        """После рестарта открытый месячный опрос получает reminder и close jobs."""
        _create_open_monthly_game(test_db)
        FixedDatetime.fixed_now_utc = datetime(
            2026, 4, 28, 12, 0, tzinfo=UTC
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)

        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        with patch("src.scheduler.get_poll_templates", return_value=[]):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        jobs = {job.id: job for job in scheduler.get_jobs()}
        assert "monthly_subs_reminder" in jobs
        assert "monthly_subs_close" in jobs
        assert "monthly_subs_open" not in jobs
        assert "monthly_subs_clear" not in jobs
        assert jobs["monthly_subs_reminder"].trigger.run_date == datetime(
            2026, 4, 28, 15, 0, tzinfo=ZoneInfo("UTC")
        )
        assert jobs["monthly_subs_close"].trigger.run_date == datetime(
            2026, 4, 28, 19, 0, tzinfo=ZoneInfo("UTC")
        )

    def test_setup_scheduler_restores_active_monthly_close_after_reminder(
        self, monkeypatch: pytest.MonkeyPatch, test_db: DB
    ):
        """Если 18:00 уже прошло, рестарт не дублирует reminder, но закрытие остаётся."""
        _create_open_monthly_game(test_db)
        FixedDatetime.fixed_now_utc = datetime(
            2026, 4, 28, 16, 0, tzinfo=UTC
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)

        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        with patch("src.scheduler.get_poll_templates", return_value=[]):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        jobs = {job.id: job for job in scheduler.get_jobs()}
        assert "monthly_subs_reminder" not in jobs
        assert jobs["monthly_subs_close"].trigger.run_date == datetime(
            2026, 4, 28, 19, 0, tzinfo=ZoneInfo("UTC")
        )

    def test_setup_scheduler_restores_overdue_active_monthly_close_immediately(
        self, monkeypatch: pytest.MonkeyPatch, test_db: DB
    ):
        """Если дедлайн прошёл во время простоя, закрытие ставится сразу после старта."""
        _create_open_monthly_game(test_db)
        FixedDatetime.fixed_now_utc = datetime(
            2026, 4, 28, 20, 0, tzinfo=UTC
        )
        monkeypatch.setattr("src.scheduler.datetime", FixedDatetime)

        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        with patch("src.scheduler.get_poll_templates", return_value=[]):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        jobs = {job.id: job for job in scheduler.get_jobs()}
        assert "monthly_subs_reminder" not in jobs
        assert jobs["monthly_subs_close"].trigger.run_date == datetime(
            2026, 4, 28, 20, 0, 1, tzinfo=ZoneInfo("UTC")
        )

    def test_setup_scheduler_poll_closure_timing(
        self, caplog: pytest.LogCaptureFixture, test_db: DB
    ):
        """Тест логики закрытия опроса за 30 минут до игры с учетом переходов через полночь/дни."""
        import logging

        caplog.set_level(logging.INFO)
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = BotStateService(test_db, default_chat_id=-1001234567890)
        poll_service = PollService(test_db)

        test_polls = [
            # 1. Обычное время: 18:00 -> 17:30
            make_poll_template(
                "normal", 1, open_day="wed", game_day="wed", game_hour_utc=18, cost=0
            ),
            # 2. Переход через полночь: 00:15 -> 23:45 (предыдущий день)
            make_poll_template(
                "midnight_crossover",
                2,
                game_day="tue",
                game_hour_utc=0,
                game_minute_utc=15,
                cost=0,
            ),
            # 3. Переход через начало недели: Mon 00:20 -> Sun 23:50
            make_poll_template(
                "week_crossover",
                3,
                open_day="sat",
                game_day="mon",
                game_hour_utc=0,
                game_minute_utc=20,
                cost=0,
            ),
        ]

        with patch("src.scheduler.get_poll_templates", return_value=test_polls):
            setup_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

            # Проверяем через логи, так как они содержат вычисленное время закрытия
            log_text = caplog.text
            assert "ЗАКРЫТИЕ: WED 17:30 UTC (игра WED в 18:00) - normal" in log_text
            assert (
                "ЗАКРЫТИЕ: MON 23:45 UTC (игра TUE в 00:15) - midnight_crossover"
                in log_text
            )
            assert (
                "ЗАКРЫТИЕ: SUN 23:50 UTC (игра MON в 00:20) - week_crossover"
                in log_text
            )

            # Также проверим, что задачи действительно добавлены в планировщик
            jobs = {job.name: job for job in scheduler.get_jobs()}
            assert "normal (закрытие)" in jobs
            assert "midnight_crossover (закрытие)" in jobs
            assert "week_crossover (закрытие)" in jobs


class TestRefreshScheduler:
    """Регрессионные тесты для refresh_scheduler."""

    @patch("src.scheduler.get_poll_templates")
    async def test_refresh_removes_monthly_subs_jobs(
        self, mock_get_templates, test_db: DB
    ):
        """Регрессия #2: refresh_scheduler должен удалять monthly_subs_* задачи.

        При отключении последнего платного опроса задачи monthly_subs_*
        не должны оставаться в планировщике.
        """
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = MagicMock(spec=BotStateService)
        poll_service = MagicMock(spec=PollService)

        # Добавляем фейковые monthly_subs_* задачи
        scheduler.add_job(
            lambda: None,
            "date",
            id="monthly_subs_open",
            name="Абонемент (открытие)",
            run_date="2030-01-01",
        )
        scheduler.add_job(
            lambda: None,
            "date",
            id="monthly_subs_close",
            name="Абонемент (закрытие)",
            run_date="2030-01-02",
        )

        # Ни одного платного опроса — monthly не должен быть запланирован
        mock_get_templates.return_value = [
            make_poll_template("Test", cost=0),
        ]
        scheduler.start()

        refresh_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        job_ids = {job.id for job in scheduler.get_jobs()}
        assert "monthly_subs_open" not in job_ids
        assert "monthly_subs_close" not in job_ids
        # backup_cleanup должен остаться
        assert "backup_cleanup" not in job_ids  # не добавлялся в этот scheduler

        scheduler.shutdown()

    @patch("src.scheduler.get_poll_templates")
    async def test_refresh_removes_poll_open_close_jobs(
        self, mock_get_templates, test_db: DB
    ):
        """refresh_scheduler должен удалять poll_open_* и poll_close_* задачи."""
        scheduler = AsyncIOScheduler(timezone="UTC")
        bot = MagicMock()
        bot_state_service = MagicMock(spec=BotStateService)
        poll_service = MagicMock(spec=PollService)

        # Добавляем фейковые задачи
        scheduler.add_job(
            lambda: None,
            "date",
            id="poll_open_1",
            run_date="2030-01-01",
        )
        scheduler.add_job(
            lambda: None,
            "date",
            id="poll_close_1",
            run_date="2030-01-01",
        )

        mock_get_templates.return_value = []
        scheduler.start()

        refresh_scheduler(scheduler, bot, bot_state_service, poll_service, db=test_db)

        job_ids = {job.id for job in scheduler.get_jobs()}
        assert "poll_open_1" not in job_ids
        assert "poll_close_1" not in job_ids

        scheduler.shutdown()
