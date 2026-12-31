"""Планировщик задач для автоматической отправки опросов."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from returns.result import Failure, Success

from .db import (
    cleanup_old_backups,
    get_game_skips,
    get_open_game_by_template_id,
    get_open_monthly_game,
    get_poll_templates,
)
from .db2 import DB, clear_paid_poll_subscriptions
from .services import BotStateService, PollService
from .types import PollTemplate
from .utils import (
    WEEKDAY_TO_INDEX,
    enabled_paid_polls,
    is_game_skipped,
    next_game_moscow,
    previous_hall_day,
)

MONTHLY_MISFIRE_GRACE_SECONDS = 60 * 60
MONTHLY_RECONCILIATION_JOB_ID = "monthly_subs_reconcile"


def _upcoming_game_is_skipped(db: DB, poll_template_id: int) -> bool:
    skips = get_game_skips(db)
    if not skips:
        return False

    # Опрос может открываться за несколько дней до игры.
    for poll in get_poll_templates(db):
        if poll["id"] != poll_template_id:
            continue
        game = next_game_moscow(poll, datetime.now(ZoneInfo("UTC")))
        return is_game_skipped(game.date(), poll_template_id, skips)
    return False


def create_poll_job(
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    poll_template_id: int | None = None,
    *,
    db: DB,
    monthly: bool = False,
    monthly_target_month: str | None = None,
) -> Callable[[], Awaitable[None]]:
    """
    Создаёт асинхронную задачу для отправки опроса.

    Args:
        bot: Экземпляр бота
        bot_state_service: Сервис состояния бота
        poll_service: Сервис опросов
        db: Соединение с БД в потоке event loop

    Returns:
        Асинхронная функция-задача для планировщика
    """

    async def job() -> None:
        chat_id: int = bot_state_service.get_chat_id()
        if monthly:
            if monthly_target_month is None:
                new_chat_id = await poll_service.open_monthly_subscription_poll(
                    bot,
                    chat_id,
                    bot_state_service.is_enabled(),
                )
            else:
                new_chat_id = await poll_service.open_monthly_subscription_poll(
                    bot,
                    chat_id,
                    bot_state_service.is_enabled(),
                    monthly_target_month,
                )
        else:
            if poll_template_id is None:
                logging.warning(
                    "⚠️ poll_template_id не задан для regular poll job, открытие пропущено"
                )
                return
            if _upcoming_game_is_skipped(db, poll_template_id):
                return
            result = await poll_service.open_regular_poll(
                bot,
                chat_id,
                poll_template_id,
                bot_state_service.is_enabled(),
            )
            new_chat_id = result.chat_id
        if new_chat_id != chat_id:
            bot_state_service.set_chat_id(new_chat_id)

    return job


def create_close_poll_job(
    bot: Bot,
    poll_service: PollService,
    poll_template_id: int | None = None,
    monthly: bool = False,
    *,
    db: DB,
    scheduler: AsyncIOScheduler | None = None,
    bot_state_service: BotStateService | None = None,
) -> Callable[[], Awaitable[None]]:
    """
    Создаёт асинхронную задачу для закрытия опроса.

    Args:
        bot: Экземпляр бота
        poll_service: Сервис опросов
        db: Соединение с БД в потоке event loop

    Returns:
        Асинхронная функция-задача для планировщика
    """

    async def job() -> None:
        game = (
            get_open_monthly_game(db)
            if monthly
            else (
                get_open_game_by_template_id(db, poll_template_id)
                if poll_template_id is not None
                else None
            )
        )
        if game is None:
            return
        await poll_service.close_poll(bot, str(game["poll_id"]))

        if monthly and scheduler is not None and bot_state_service is not None:
            if get_open_monthly_game(db) is None:
                reconcile_monthly_subscription_jobs(
                    scheduler, bot, bot_state_service, poll_service, db=db
                )
            else:
                logging.warning(
                    "⚠️ Месячный опрос остался открытым после закрытия; "
                    "следующий цикл пока не запланирован"
                )

    return job


def create_reminder_job(
    bot: Bot,
    message: str,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
) -> Callable[[], Awaitable[None]]:
    """
    Создаёт асинхронную задачу для напоминания об окончании голосования.

    Args:
        bot: Экземпляр бота
        message: Текст напоминания
        bot_state_service: Сервис состояния бота
        poll_service: Сервис опросов
        db: Соединение с БД в потоке event loop

    Returns:
        Асинхронная функция-задача для планировщика
    """

    async def job() -> None:
        game = get_open_monthly_game(db)
        if game is None:
            return
        chat_id: int = bot_state_service.get_chat_id()
        await bot.send_message(chat_id=chat_id, text=message)

    return job


def reconcile_monthly_subscription_jobs(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
) -> None:
    """Восстанавливает месячные jobs из актуального состояния БД."""
    _schedule_monthly_subscription_poll(
        scheduler, bot, bot_state_service, poll_service, get_poll_templates(db), db=db
    )


def _schedule_monthly_reconciliation_job(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
) -> None:
    """Добавляет ежедневную страховочную сверку месячного расписания."""

    async def reconciliation_job() -> None:
        reconcile_monthly_subscription_jobs(
            scheduler, bot, bot_state_service, poll_service, db=db
        )

    scheduler.add_job(
        reconciliation_job,
        trigger=CronTrigger(
            hour=3,
            minute=5,
            timezone="Europe/Moscow",
        ),
        id=MONTHLY_RECONCILIATION_JOB_ID,
        name="Абонемент (сверка расписания)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )


async def stop_background_tasks(
    scheduler: AsyncIOScheduler, poll_service: PollService
) -> None:
    if scheduler.running:
        scheduler.shutdown()
        # AsyncIOScheduler ставит отмену задач в очередь текущего цикла.
        await asyncio.sleep(0)
    await poll_service.stop_updates()


def setup_scheduler(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
) -> None:
    """
    Настройка планировщика задач из базы данных.

    Args:
        scheduler: Экземпляр планировщика
        bot: Экземпляр бота
        bot_state_service: Сервис состояния бота
        poll_service: Сервис опросов
        db: Соединение с БД в потоке event loop
    """
    # Синхронную очистку файлов APScheduler запускает в другом потоке.
    scheduler.add_job(
        cleanup_old_backups,
        args=(db.path,),
        trigger=CronTrigger(hour=0, minute=15, timezone="UTC"),
        id="backup_cleanup",
        name="Бэкапы (очистка)",
        replace_existing=True,
    )
    _schedule_monthly_reconciliation_job(
        scheduler, bot, bot_state_service, poll_service, db=db
    )

    # Загружаем шаблоны опросов из БД
    poll_templates = get_poll_templates(db)
    enabled_poll_templates = [poll for poll in poll_templates if poll["enabled"] == 1]
    disabled_count = len(poll_templates) - len(enabled_poll_templates)

    if not poll_templates:
        logging.warning("⚠️ Расписание опросов не найдено в базе данных.")
        _schedule_monthly_subscription_poll(
            scheduler, bot, bot_state_service, poll_service, [], db=db
        )
        return

    if not enabled_poll_templates:
        logging.warning(
            "⚠️ Все шаблоны опросов выключены. "
            f"Найдено: {len(poll_templates)}, включено: 0, выключено: {disabled_count}"
        )
        _schedule_monthly_subscription_poll(
            scheduler,
            bot,
            bot_state_service,
            poll_service,
            enabled_poll_templates,
            db=db,
        )
        return

    logging.info(
        "⏰ Настройка планировщика: "
        f"всего={len(poll_templates)}, включено={len(enabled_poll_templates)}, "
        f"выключено={disabled_count}"
    )

    _apply_scheduler_jobs(
        scheduler, bot, bot_state_service, poll_service, enabled_poll_templates, db=db
    )

    _schedule_monthly_subscription_poll(
        scheduler, bot, bot_state_service, poll_service, poll_templates, db=db
    )


def refresh_scheduler(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
) -> None:
    """
    Перезагружает расписание опросов из БД без перезапуска бота.

    Используется при включении/выключении шаблонов через /hall,
    чтобы изменения применялись немедленно.
    """
    # Удаляем все существующие задачи опросов и месячных подписок
    # (но не backup_cleanup)
    jobs_to_remove = [
        job.id
        for job in scheduler.get_jobs()
        if job.id.startswith("poll_open_")
        or job.id.startswith("poll_close_")
        or job.id.startswith("monthly_subs_")
    ]
    for job_id in jobs_to_remove:
        scheduler.remove_job(job_id)
        logging.debug(f"🗑️ Удалена задача: {job_id}")

    _schedule_monthly_reconciliation_job(
        scheduler, bot, bot_state_service, poll_service, db=db
    )

    # Перезагружаем из БД
    poll_templates = get_poll_templates(db)
    enabled_poll_templates = [poll for poll in poll_templates if poll["enabled"] == 1]

    _apply_scheduler_jobs(
        scheduler, bot, bot_state_service, poll_service, enabled_poll_templates, db=db
    )

    _schedule_monthly_subscription_poll(
        scheduler, bot, bot_state_service, poll_service, poll_templates, db=db
    )

    logging.info(
        f"✅ Планировщик обновлён: {len(enabled_poll_templates)} шаблонов включено"
    )


def _apply_scheduler_jobs(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    enabled_poll_templates: list[PollTemplate],
    *,
    db: DB,
) -> None:
    """Добавляет задачи открытия и закрытия для включённых шаблонов."""
    if not enabled_poll_templates:
        logging.warning("⚠️ Все шаблоны опросов выключены.")
        return

    logging.info(
        f"⏰ Настройка планировщика: включено={len(enabled_poll_templates)}"
    )

    for poll_config in enabled_poll_templates:
        poll_name = poll_config["name"]
        poll_template_id = poll_config["id"]
        # Время открытия опроса
        open_day = poll_config["open_day"]
        open_hour_utc = poll_config["open_hour_utc"]
        open_minute_utc = poll_config["open_minute_utc"]
        # Время проведения игры
        game_day = poll_config["game_day"]
        game_hour_utc = poll_config["game_hour_utc"]
        game_minute_utc = poll_config["game_minute_utc"]

        # === Задача открытия опроса ===
        # Используем poll_template_id вместо индекса для стабильных job_id
        open_job_id: str = f"poll_open_{poll_template_id}"

        open_trigger_kwargs: dict[str, Any] = {
            "hour": open_hour_utc,
            "minute": open_minute_utc,
            "timezone": "UTC",
        }

        if open_day != "*":
            open_trigger_kwargs["day_of_week"] = open_day

        poll_job: Callable[[], Awaitable[None]] = create_poll_job(
            bot,
            bot_state_service,
            poll_service,
            db=db,
            poll_template_id=poll_template_id,
        )

        scheduler.add_job(
            poll_job,
            trigger=CronTrigger(**open_trigger_kwargs),
            id=open_job_id,
            name=f"{poll_name} (открытие)",
            replace_existing=True,
        )

        if open_day == "*":
            logging.info(
                f"  📅 ОТКРЫТИЕ: Ежедневно {open_hour_utc:02d}:{open_minute_utc:02d} UTC - {poll_name}"
            )
        else:
            logging.info(
                f"  📅 ОТКРЫТИЕ: {open_day.upper()} {open_hour_utc:02d}:{open_minute_utc:02d} UTC - {poll_name}"
            )

        # === Задача закрытия опроса ===
        # Используем poll_template_id вместо индекса для стабильных job_id
        close_job_id: str = f"poll_close_{poll_template_id}"

        # Закрываем опрос за 30 минут до игры
        total_close_minutes = (game_hour_utc * 60 + game_minute_utc - 30) % (24 * 60)
        close_hour_utc = total_close_minutes // 60
        close_minute_utc = total_close_minutes % 60
        current_close_day = game_day

        close_trigger_kwargs: dict[str, Any] = {
            "hour": close_hour_utc,
            "minute": close_minute_utc,
            "timezone": "UTC",
        }

        if game_day != "*":
            # Если время закрытия перешло на предыдущий день, корректируем день недели
            if game_hour_utc * 60 + game_minute_utc < 30:
                current_close_day = previous_hall_day(game_day)
            close_trigger_kwargs["day_of_week"] = current_close_day

        close_job: Callable[[], Awaitable[None]] = create_close_poll_job(
            bot,
            poll_service,
            db=db,
            poll_template_id=poll_template_id,
        )

        scheduler.add_job(
            close_job,
            trigger=CronTrigger(**close_trigger_kwargs),
            id=close_job_id,
            name=f"{poll_name} (закрытие)",
            replace_existing=True,
        )

        if game_day == "*":
            logging.info(
                f"  🔒 ЗАКРЫТИЕ: Ежедневно {close_hour_utc:02d}:{close_minute_utc:02d} UTC (игра в {game_hour_utc:02d}:{game_minute_utc:02d}) - {poll_name}"
            )
        else:
            logging.info(
                f"  🔒 ЗАКРЫТИЕ: {current_close_day.upper()} {close_hour_utc:02d}:{close_minute_utc:02d} UTC (игра {game_day.upper()} в {game_hour_utc:02d}:{game_minute_utc:02d}) - {poll_name}"
            )

    logging.info(
        f"✅ Планировщик настроен: {len(enabled_poll_templates) * 2} задач добавлено"
    )


def _schedule_monthly_subscription_poll(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    poll_templates: list[PollTemplate],
    *,
    db: DB,
) -> None:
    """
    Планирует ежемесячный опрос на абонемент для платных игр.
    """
    moscow_tz = ZoneInfo("Europe/Moscow")
    utc_tz = ZoneInfo("UTC")
    now_moscow = datetime.now(tz=moscow_tz)

    open_monthly_game = get_open_monthly_game(db)
    if open_monthly_game is not None:
        opened_at = str(open_monthly_game.get("opened_at") or "")
        opened_moscow = _parse_datetime_to_moscow(opened_at, moscow_tz)
        if opened_moscow is None:
            logging.warning(
                "⚠️ Открытый месячный опрос найден, но opened_at некорректен: %s",
                opened_at,
            )
            return
        _schedule_active_monthly_subscription_poll(
            scheduler,
            bot,
            bot_state_service,
            poll_service,
            db=db,
            opened_moscow=opened_moscow,
            now_moscow=now_moscow,
            utc_tz=utc_tz,
        )
        return

    paid_polls = enabled_paid_polls(poll_templates)
    if not paid_polls:
        logging.info("ℹ️ Платные опросы не найдены, месячный опрос не запланирован")
        return

    skips = get_game_skips(db)

    def month_bounds(base: datetime) -> tuple[datetime, datetime]:
        # Границы считаем в МСК, потому что правило запуска месячного опроса
        # привязано к локальному календарному месяцу игроков.
        month_start = base.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if base.month == 12:
            next_month = base.replace(year=base.year + 1, month=1, day=1)
        else:
            next_month = base.replace(month=base.month + 1, day=1)
        next_month = next_month.replace(hour=0, minute=0, second=0, microsecond=0)
        return month_start, next_month

    def last_game_in_month(
        month_start_moscow: datetime, next_month_start_moscow: datetime
    ) -> datetime | None:
        # Расписание игр хранится в UTC, но "последняя игра месяца" должна
        # определяться по московскому месяцу. Поэтому перебираем UTC-даты,
        # переводим каждую найденную игру в МСК и только потом фильтруем месяц.
        utc_start = month_start_moscow.astimezone(utc_tz)
        utc_end = next_month_start_moscow.astimezone(utc_tz)
        end_date = (utc_end - timedelta(seconds=1)).date()
        last_game: datetime | None = None
        for poll in paid_polls:
            hall_id = poll["id"]
            game_day = poll["game_day"]
            game_hour_utc = poll["game_hour_utc"]
            game_minute_utc = poll["game_minute_utc"]
            current_date = utc_start.date()
            while current_date <= end_date:
                if (
                    game_day == "*"
                    or WEEKDAY_TO_INDEX[game_day] == current_date.weekday()
                ):
                    dt_utc = datetime(
                        current_date.year,
                        current_date.month,
                        current_date.day,
                        game_hour_utc,
                        game_minute_utc,
                        tzinfo=utc_tz,
                    )
                    dt_moscow = dt_utc.astimezone(moscow_tz)
                    if (
                        month_start_moscow <= dt_moscow < next_month_start_moscow
                        and (last_game is None or dt_moscow > last_game)
                        and not is_game_skipped(dt_moscow.date(), hall_id, skips)
                    ):
                        last_game = dt_moscow
                current_date += timedelta(days=1)
        return last_game

    month_start, next_month_start = month_bounds(now_moscow)
    last_game = last_game_in_month(month_start, next_month_start)
    # Если все игры отменены или время открытия уже прошло, берём следующий месяц.
    if last_game is None or last_game.replace(hour=22, minute=0) <= now_moscow:
        month_start, next_month_start = month_bounds(next_month_start)
        last_game = last_game_in_month(month_start, next_month_start)
        if last_game is None:
            logging.warning(
                "⚠️ Не удалось найти последнюю игру следующего месяца для платных опросов"
            )
            return

    open_moscow = last_game.replace(hour=22, minute=0, second=0, microsecond=0)
    target_month = next_month_start.strftime("%Y-%m")

    # Перед открытием сбрасываем старые платные подписки, на следующий день
    # напоминаем о дедлайне, а закрываем голосование ровно через 24 часа.
    clear_moscow = open_moscow - timedelta(minutes=1)
    reminder_moscow = (open_moscow + timedelta(days=1)).replace(
        hour=18, minute=0, second=0, microsecond=0
    )
    close_moscow = open_moscow + timedelta(hours=24)

    def to_utc(dt_moscow: datetime) -> datetime:
        return dt_moscow.astimezone(utc_tz)

    open_job_id = "monthly_subs_open"
    clear_job_id = "monthly_subs_clear"
    reminder_job_id = "monthly_subs_reminder"
    close_job_id = "monthly_subs_close"

    # Даже без await задача должна выполняться в потоке event loop, где открыт SQLite.
    async def clear_job() -> None:
        match clear_paid_poll_subscriptions(db):
            case Success(None):
                db.logger.info("✅ Подписки для платных опросов очищены")
            case Failure(error):
                raise RuntimeError(
                    f"Ошибка при очистке подписок для платных опросов: {error}"
                )
            case unexpected:
                raise TypeError(
                    f"Неизвестный результат очистки подписок: {unexpected!r}"
                )

    scheduler.add_job(
        clear_job,
        trigger=DateTrigger(run_date=to_utc(clear_moscow)),
        id=clear_job_id,
        name="Абонемент (очистка подписок)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )

    poll_job = create_poll_job(
        bot,
        bot_state_service,
        poll_service,
        db=db,
        monthly=True,
        monthly_target_month=target_month,
    )
    scheduler.add_job(
        poll_job,
        trigger=DateTrigger(run_date=to_utc(open_moscow)),
        id=open_job_id,
        name="Абонемент (открытие)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )

    reminder_text = (
        "⏰ Напоминание: голосование за абонемент заканчивается сегодня в 22:00 МСК."
    )
    reminder_job = create_reminder_job(
        bot, reminder_text, bot_state_service, poll_service, db=db
    )
    scheduler.add_job(
        reminder_job,
        trigger=DateTrigger(run_date=to_utc(reminder_moscow)),
        id=reminder_job_id,
        name="Абонемент (напоминание)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )

    close_job = create_close_poll_job(
        bot,
        poll_service,
        db=db,
        monthly=True,
        scheduler=scheduler,
        bot_state_service=bot_state_service,
    )
    scheduler.add_job(
        close_job,
        trigger=DateTrigger(run_date=to_utc(close_moscow)),
        id=close_job_id,
        name="Абонемент (закрытие)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )

    logging.info(
        "📆 Месячный опрос на абонемент запланирован: "
        f"target_month={target_month}, очистка={clear_moscow}, "
        f"открытие={open_moscow}, напоминание={reminder_moscow}, "
        f"закрытие={close_moscow}"
    )


def _parse_datetime_to_moscow(value: str, moscow_tz: ZoneInfo) -> datetime | None:
    """Парсит ISO datetime из БД и возвращает timezone-aware время в МСК."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(moscow_tz)


def _schedule_active_monthly_subscription_poll(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    bot_state_service: BotStateService,
    poll_service: PollService,
    *,
    db: DB,
    opened_moscow: datetime,
    now_moscow: datetime,
    utc_tz: ZoneInfo,
) -> None:
    """Планирует оставшиеся задачи уже открытого месячного опроса после рестарта."""
    reminder_job_id = "monthly_subs_reminder"
    close_job_id = "monthly_subs_close"

    reminder_moscow = (opened_moscow + timedelta(days=1)).replace(
        hour=18, minute=0, second=0, microsecond=0
    )
    close_moscow = opened_moscow + timedelta(hours=24)

    def to_utc(dt_moscow: datetime) -> datetime:
        return dt_moscow.astimezone(utc_tz)

    if reminder_moscow > now_moscow:
        reminder_text = (
            "⏰ Напоминание: голосование за абонемент заканчивается сегодня в 22:00 МСК."
        )
        reminder_job = create_reminder_job(
            bot, reminder_text, bot_state_service, poll_service, db=db
        )
        scheduler.add_job(
            reminder_job,
            trigger=DateTrigger(run_date=to_utc(reminder_moscow)),
            id=reminder_job_id,
            name="Абонемент (напоминание)",
            replace_existing=True,
            misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
        )
    else:
        logging.info(
            "ℹ️ Напоминание для открытого месячного опроса уже прошло: %s",
            reminder_moscow,
        )

    close_run_moscow = close_moscow
    if close_moscow <= now_moscow:
        close_run_moscow = now_moscow + timedelta(seconds=1)
        logging.warning(
            "⚠️ Открытый месячный опрос просрочен, закрытие запланировано немедленно: %s",
            close_run_moscow,
        )

    close_job = create_close_poll_job(
        bot,
        poll_service,
        db=db,
        monthly=True,
        scheduler=scheduler,
        bot_state_service=bot_state_service,
    )
    scheduler.add_job(
        close_job,
        trigger=DateTrigger(run_date=to_utc(close_run_moscow)),
        id=close_job_id,
        name="Абонемент (закрытие)",
        replace_existing=True,
        misfire_grace_time=MONTHLY_MISFIRE_GRACE_SECONDS,
    )

    logging.info(
        "📆 Открытый месячный опрос восстановлен в планировщике: "
        f"напоминание={reminder_moscow}, закрытие={close_run_moscow}"
    )
