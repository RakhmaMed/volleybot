"""Сервис для управления состоянием опросов."""

import asyncio
import json
import logging
import sqlite3
from asyncio import Task
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramMigrateToChat,
    TelegramNetworkError,
)
from pydantic import TypeAdapter, ValidationError
from returns.result import Failure, Success

from .. import db2
from ..config import (
    ADMIN_USER_ID,
    MAX_PLAYERS,
    MIN_PLAYERS,
    PAYMENT_BANK,
    PAYMENT_NAME,
    PAYMENT_PHONE,
    POLL_OPTIONS,
    RESERVE_PLAYERS,
)
from ..db2 import DB, POLL_STATE_KEY
from ..poll import PollData, PollRoster, VoterInfo, build_regular_poll_roster
from ..types import (
    DBResult,
    GameInfo,
    GameSkips,
    HallBreakdown,
    HallNamesByPlayer,
    InvariantViolation,
    MonthlyVotes,
    NotFound,
    PollCreationSpec,
    PollTemplate,
    PollTemplateId,
    SubscriberCharge,
    SubscriptionResult,
    VotersByHallName,
)
from ..utils import (
    call_with_network_retry,
    enabled_paid_polls,
    escape_html,
    format_player_link,
    get_next_month_str,
    is_game_skipped,
    monthly_game_schedule,
    next_game_moscow,
    normalize_telegram_username,
    retry_async,
    save_error_dump,
)
from .state import StateError, invalid_state, require_state

# Эти сценарии ещё не разбирают DBResult. Восстановление состояния не должно
# загружать их зависимости или подменять их одноимёнными функциями DB2.
lazy from ..db import (
    add_transaction,
    close_game,
    count_player_regular_participations,
    create_backup,
    create_game,
    ensure_player,
    get_fund_balance,
    get_game,
    get_game_skips,
    get_monthly_game_by_target_month,
    get_open_game_by_template_id,
    get_open_monthly_game,
    get_player_balance,
    get_player_info,
    get_poll_templates,
    get_regular_games_for_date,
    get_single_game_income_stats,
    load_monthly_votes,
    save_game_participants,
    save_poll_template,
    update_game_info_message,
    update_game_last_info_text,
    update_player_and_transaction_atomic,
    update_player_balance,
)

logger = logging.getLogger(__name__)

# ── Константы бюджетного расчёта абонемента ──────────────────────────────────
AVG_SINGLES_PER_GAME = 7  # Среднее кол-во разовых игроков за игру
SINGLE_GAME_PRICE = 150  # Цена разового входа (руб.)
SINGLE_GAME_STATS_MONTHS_BACK = 3  # Окно истории для прогноза разовых игроков
HALL_SINGLE_GAME_STATS_MIN_GAMES = 2  # Минимум игр для статистики конкретного зала
GLOBAL_SINGLE_GAME_STATS_MIN_GAMES = 4  # Минимум игр для общей статистики
GAMES_PER_MONTH = 4  # fallback для '*'/некорректного дня
SAFETY_K = 0.7  # Коэффициент надёжности (риск неявки)
TARGET_GROWTH = 1000  # Желаемый прирост казны в месяц (руб.)
SAVINGS_BUFFER = 6000  # Целевая «подушка» казны (руб.)
COMBO_DISCOUNT_COEFF = 1.7  # Комбо за 2 зала = 1.7× одного зала (скидка ~15%)
MIN_SUB_PRICE = 400  # Минимальная цена абонемента за 1 зал
SUB_PRICE_DISCOUNT_SUBS_THRESHOLD = 18  # После этого порога можно уйти ниже MIN
DISCOUNTED_MIN_SUB_PRICE = 100  # Абсолютный минимум при высокой загрузке зала
MAX_SUB_PRICE = 500  # Максимальная цена абонемента за 1 зал
DEFAULT_SUB_PRICE = 450  # Цена по умолчанию, если нет подписчиков
PLAYERS_LIST_UPDATE_DELAY_SECONDS = 5  # Задержка перед обновлением списка игроков
GUEST_FREE_FIRST_GAMES = 4


def _group_monthly_votes(
    votes: MonthlyVotes, option_poll_names: list[str | None]
) -> VotersByHallName:
    """Сопоставляет выборы со снимком вариантов именно этого опроса."""
    by_poll: VotersByHallName = {}
    for player_id, indexes in votes.items():
        for index in indexes:
            if type(index) is not int or not 0 <= index < len(option_poll_names):
                raise ValueError(f"Неизвестный вариант ответа игрока {player_id}")
            name = option_poll_names[index]
            # "Смотреть результат" — корректный ответ, но не подписка.
            if name is not None:
                by_poll.setdefault(name, set()).add(player_id)
    return by_poll


def _subscription_price_weight(hall_count: int) -> float:
    """Возвращает вес подписчика в расчёте цены для выбранного числа залов."""
    if hall_count <= 1:
        return 1.0
    discounted_hall_weight = COMBO_DISCOUNT_COEFF / 2
    return hall_count * discounted_hall_weight


def _round_subscription_price(value: float) -> int:
    """Округляет цену абонемента до 10 рублей."""
    return round(value / 10) * 10


def calculate_subscription(
    paid_polls: list[PollTemplate],
    votes_by_poll: VotersByHallName,
    target_month: str | None = None,
    fund_balance: int = 0,
    single_game_income_stats: dict[str, Any] | None = None,
    game_skips: GameSkips | None = None,
) -> SubscriptionResult:
    """
    Бюджетный расчёт стоимости абонемента без побочных эффектов.

    Держит единую цену абонемента за каждый зал в диапазоне 400-500 руб.,
    но при высокой загрузке хотя бы одного зала может опустить её до 100 руб.
    Недостающая часть аренды покрывается ожидаемым доходом с разовых игроков.
    Подписчики на 2+ зала получают комбо-скидку (~15%) за каждый выбранный зал.

    Args:
        paid_polls: шаблоны залов, участвующих в расчёте абонемента.
        votes_by_poll: маппинг ``poll_name → {user_id, …}`` из голосования.
        target_month: месяц расчёта в формате ``YYYY-MM``.
        fund_balance: текущий баланс казны (влияет на целевую сумму сбора).
        single_game_income_stats: исторический доход с разовых игроков из БД.

    Returns:
        :class:`SubscriptionResult` с разбивкой по залам и списаниями по
        подписчикам.
    """
    # --- 1. Собираем данные по залам ---
    if not target_month:
        target_month = datetime.now().strftime("%Y-%m")

    paid_poll_rows: list[HallBreakdown] = []

    for template in paid_polls:
        name = template["name"]
        poll_template_id = template["id"]
        cost_per_game = template["cost_per_game"]
        games_in_month, skipped_dates = monthly_game_schedule(
            template, target_month, game_skips or []
        )
        monthly_rent = cost_per_game * games_in_month
        subs_set = votes_by_poll.get(name, set())
        num_subs = len(subs_set)

        if monthly_rent <= 0:
            continue

        paid_poll_rows.append(
            HallBreakdown(
                poll_template_id=poll_template_id,
                name=name,
                cost_per_game=cost_per_game,
                games_in_month=games_in_month,
                skipped_dates=skipped_dates,
                monthly_rent=monthly_rent,
                num_subs=num_subs,
                per_person=0,  # заполним ниже
            )
        )

    total_rent = sum(h.monthly_rent for h in paid_poll_rows)

    # --- 2. Классифицируем подписчиков по количеству выбранных залов ---
    user_halls: HallNamesByPlayer = {}
    for hall in paid_poll_rows:
        for uid in votes_by_poll.get(hall.name, set()):
            user_halls.setdefault(uid, []).append(hall.name)

    # --- 3. Прогноз дохода с разовых игроков ---
    # Историческая статистика приходит из БД как средний доход с разовых за одну
    # закрытую платную игру. Нам нужен прогноз на будущий месяц, поэтому для
    # каждого зала переводим средний доход в число разовых игроков, ограничиваем
    # его свободными местами после абонементов и умножаем на число игр этого зала.
    #
    # Fallback сохраняет старое поведение: если истории недостаточно, считаем,
    # что на каждой игре будет AVG_SINGLES_PER_GAME разовых игроков по
    # SINGLE_GAME_PRICE рублей.
    fallback_income_per_game = AVG_SINGLES_PER_GAME * SINGLE_GAME_PRICE
    global_stats = (
        single_game_income_stats.get("global", {})
        if isinstance(single_game_income_stats, dict)
        else {}
    )
    by_poll_template_id = (
        single_game_income_stats.get("by_poll_template_id", {})
        if isinstance(single_game_income_stats, dict)
        else {}
    )
    global_games_count = int(global_stats.get("games_count", 0) or 0)
    global_avg_income = float(global_stats.get("avg_income_per_game", 0.0) or 0.0)

    expected_singles_income_before_safety = 0.0
    for hall in paid_poll_rows:
        avg_income_per_game = fallback_income_per_game
        hall_stats = by_poll_template_id.get(hall.poll_template_id)

        # Приоритет 1: статистика конкретного зала. Она точнее общей, потому что
        # понедельник и пятница могут стабильно собирать разное число разовых
        # игроков. Используем её только после минимального числа закрытых игр,
        # чтобы одна случайная игра не задавала цену абонемента.
        hall_games_count = (
            int(hall_stats.get("games_count", 0) or 0) if hall_stats else 0
        )
        if hall_stats and hall_games_count >= HALL_SINGLE_GAME_STATS_MIN_GAMES:
            avg_income_per_game = float(
                hall_stats.get("avg_income_per_game", 0.0) or 0.0
            )
        # Приоритет 2: общая статистика по платным играм. Это полезно для новых
        # залов без собственной истории, но только когда общая выборка уже не
        # совсем мала.
        elif global_games_count >= GLOBAL_SINGLE_GAME_STATS_MIN_GAMES:
            avg_income_per_game = global_avg_income

        expected_single_players_per_game = avg_income_per_game / SINGLE_GAME_PRICE
        max_single_players_per_game = max(
            (MAX_PLAYERS + RESERVE_PLAYERS) - hall.num_subs, 0
        )
        capped_single_players_per_game = min(
            expected_single_players_per_game, max_single_players_per_game
        )

        # На этом шаге сумма ещё без SAFETY_K: это консервативный доход с разовых,
        # ограниченный свободными местами после абонементов.
        expected_singles_income_before_safety += (
            capped_single_players_per_game * SINGLE_GAME_PRICE * hall.games_in_month
        )

    # SAFETY_K применяем один раз ко всему прогнозу как консервативную скидку на
    # риск неявок/слабого месяца. Старый расчет делал то же самое.
    expected_singles_income = round(expected_singles_income_before_safety * SAFETY_K)

    # --- 4. Корректировка целевой суммы по состоянию казны ---
    if fund_balance >= SAVINGS_BUFFER * 1.5:
        adjustment = -1000
    elif fund_balance >= SAVINGS_BUFFER:
        adjustment = 0
    else:
        adjustment = TARGET_GROWTH

    # --- 5. Сколько нужно собрать с подписчиков ---
    needed_from_subs = total_rent + adjustment - expected_singles_income

    # --- 6. Расчёт единой цены за 1 зал ---
    divisor = sum(
        _subscription_price_weight(len(halls)) for halls in user_halls.values()
    )

    if divisor > 0:
        raw_price = needed_from_subs / divisor
    else:
        raw_price = DEFAULT_SUB_PRICE

    # Ограничиваем диапазоном и округляем до 10 руб. Если хотя бы один платный
    # зал собрал больше порога подписчиков, разрешаем общей цене уйти ниже MIN.
    min_price = (
        DISCOUNTED_MIN_SUB_PRICE
        if any(h.num_subs > SUB_PRICE_DISCOUNT_SUBS_THRESHOLD for h in paid_poll_rows)
        else MIN_SUB_PRICE
    )
    price_per_hall = max(min_price, min(MAX_SUB_PRICE, raw_price))
    price_per_hall = _round_subscription_price(price_per_hall)

    # --- 7. Тарифы по количеству залов ---
    max_hall_count = max((len(halls) for halls in user_halls.values()), default=2)
    max_hall_count = max(max_hall_count, 2)
    tier_prices = {
        hall_count: _round_subscription_price(
            price_per_hall * _subscription_price_weight(hall_count)
        )
        for hall_count in range(1, max_hall_count + 1)
    }
    combo_price = tier_prices[2]

    # --- 8. Заполняем per_person в paid_polls ---
    for h in paid_poll_rows:
        if h.num_subs > 0:
            h.per_person = price_per_hall

    # --- 9. Формируем списания ---
    subscriber_charges: list[SubscriberCharge] = []
    for uid, halls in sorted(user_halls.items()):
        total = tier_prices[len(halls)]
        subscriber_charges.append(
            SubscriberCharge(
                user_id=uid,
                total=total,
                halls=sorted(halls),
            )
        )

    # --- 10. Финансовый прогноз ---
    total_sub_income = sum(c.total for c in subscriber_charges)
    projected_savings = (
        fund_balance + total_sub_income + expected_singles_income - total_rent
    )

    return SubscriptionResult(
        paid_polls=paid_poll_rows,
        subscriber_charges=subscriber_charges,
        price_per_hall=price_per_hall,
        combo_price=combo_price,
        expected_singles_income=expected_singles_income,
        projected_savings=projected_savings,
        tier_prices=tier_prices,
    )


type ActivePolls = dict[str, PollData]
type CachedPoll = dict[str, object]

_POLL_CACHE = TypeAdapter(dict[str, CachedPoll])
_CACHED_VOTES = TypeAdapter(dict[str, list[int]])


def _cached_votes(raw: object) -> MonthlyVotes:
    # В JSON ключи всегда строки. Преобразуем только ID, не индексы ответов.
    # Разные записи одного ID не должны сливаться с потерей голоса.
    votes: MonthlyVotes = {}
    for key, indexes in _CACHED_VOTES.validate_python(raw, strict=True).items():
        player_id = int(key)
        if str(player_id) != key:
            raise ValueError("Некорректный ID игрока в monthly_votes")
        votes[player_id] = indexes
    return votes


def _snapshot_options(raw: str, column: str) -> object:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Некорректный JSON в games.{column}") from error


def _restore_poll(
    cached: CachedPoll,
    game: GameInfo | None,
    template: PollTemplate | None,
    votes: MonthlyVotes,
) -> PollData:
    """Собирает один опрос, не меняя снимок игры и сохранённые голоса."""
    fields = cached.copy()
    if game is not None:
        fields.update(
            kind=game["kind"],
            status=game["status"],
            poll_template_id=game["poll_template_id"],
            poll_name_snapshot=game["poll_name_snapshot"],
            question_snapshot=game["question_snapshot"],
            opened_at=game["opened_at"],
            game_date=game["game_date"],
            chat_id=game["chat_id"],
            poll_msg_id=game["poll_message_id"],
            info_msg_id=game["info_message_id"],
            final_message_id=game["final_message_id"],
            options=_snapshot_options(game["options_json"], "options_json"),
            option_poll_names=_snapshot_options(
                game["option_poll_names_json"], "option_poll_names_json"
            ),
        )
        fields.setdefault("last_message_text", game["last_info_text"])
        if game["target_month_snapshot"] is not None:
            fields["target_month"] = game["target_month_snapshot"]
        if game["kind"] == "regular":
            # Подписки могли измениться уже после записи poll_state.
            fields["subs"] = template["subs"] if template is not None else []
            fields["monthly_votes"] = {}

    if votes:
        fields["monthly_votes"] = votes
    elif "monthly_votes" in fields:
        fields["monthly_votes"] = _cached_votes(fields["monthly_votes"])

    data = PollData.model_validate(fields, strict=True, extra="forbid")
    if data.status != "open" or data.kind not in ("regular", "monthly_subscription"):
        raise ValueError("Ожидался открытый обычный или месячный опрос")
    if (
        data.game_date is not None
        and date.fromisoformat(data.game_date).isoformat() != data.game_date
    ):
        raise ValueError("Ожидалась дата игры YYYY-MM-DD")
    if data.target_month is not None:
        date.fromisoformat(f"{data.target_month}-01")
    if game is not None or data.opened_at:
        opened_at = datetime.fromisoformat(data.opened_at)
        if template is not None and data.game_date is None:
            data.game_date = next_game_moscow(template, opened_at).date().isoformat()
    for voter in data.yes_voters:
        if voter.voted_at:
            datetime.fromisoformat(voter.voted_at)
    if data.kind == "monthly_subscription":
        if len(data.options) != len(data.option_poll_names):
            raise ValueError("Количество вариантов опроса и привязок к залам различается")
        _group_monthly_votes(data.monthly_votes, data.option_poll_names)
    return data


@db2.read_snapshot
def _read_poll_state(db: DB) -> DBResult[ActivePolls]:
    """Кэш, открытые игры, абонементы и голоса должны относиться к одному снимку."""
    match db2.load_state(db, POLL_STATE_KEY, default={}):
        case Failure(error):
            return Failure(error)
        case Success(raw):
            try:
                cached = _POLL_CACHE.validate_python(raw, strict=True)
            except ValidationError as error:
                return Failure(invalid_state(POLL_STATE_KEY, error))
        case _:
            raise TypeError("load_state не вернула DBResult")

    match db2.get_open_games(db):
        case Failure(error):
            return Failure(error)
        case Success(rows):
            games = {game["poll_id"]: game for game in rows}
        case _:
            raise TypeError("get_open_games не вернула DBResult")

    templates: dict[PollTemplateId, PollTemplate] = {}
    if any(game["kind"] == "regular" for game in games.values()):
        match db2.get_poll_templates(db):
            case Failure(error):
                return Failure(error)
            case Success(halls):
                templates = {hall["id"]: hall for hall in halls}

    restored: ActivePolls = {}
    # Только при отсутствии открытых игр ищем старые опросы без строки games.
    for poll_id in games or cached:
        game = games.get(poll_id)
        template = None
        votes: MonthlyVotes = {}
        if game is None:
            match db2.get_game(db, poll_id):
                case Success(_):
                    # В этом же снимке нет открытых игр: опрос уже закрыт или отменён.
                    continue
                case Failure(NotFound("game", _)):
                    pass
                case Failure(error):
                    return Failure(error)
        elif game["kind"] == "monthly_subscription":
            match db2.load_monthly_votes(db, poll_id):
                case Failure(error):
                    return Failure(error)
                case Success(answers):
                    votes = answers
        elif game["poll_template_id"] is not None:
            template_id = game["poll_template_id"]
            template = templates.get(template_id)
            if template is None:
                return Failure(NotFound("poll_template", template_id))
        try:
            restored[poll_id] = _restore_poll(
                cached.get(poll_id, {}), game, template, votes
            )
        except ValueError as error:
            return Failure(invalid_state(f"{POLL_STATE_KEY}.{poll_id}", error))
    return Success(restored)


class PollService:
    """Сервис для управления опросами и их состоянием."""

    def __init__(self, db: DB) -> None:
        """Инициализация сервиса опросов."""
        self._db = db
        self._poll_data: ActivePolls = {}
        self._update_tasks: dict[str, Task[None] | None] = {}
        self._restore_failed = False

    async def _safe_send_message(
        self,
        bot: Bot,
        *,
        action_name: str,
        **kwargs,
    ) -> Any | None:
        return await call_with_network_retry(
            lambda: bot.send_message(**kwargs),
            action_name=action_name,
            tries=3,
            delay=2.0,
            backoff=2.0,
            max_delay=8.0,
            timeout=15.0,
            exceptions=(TelegramNetworkError, asyncio.TimeoutError, OSError),
            logger=logging.getLogger(__name__),
        )

    async def _notify_admin_failed_poll_persistence(
        self,
        bot: Bot,
        *,
        chat_id: int,
        poll_name: str,
        poll_id: str,
        poll_message_id: int,
        info_message_id: int | None,
    ) -> None:
        """Уведомляет администратора о poll, созданном в Telegram, но не сохранённом в БД."""
        if not ADMIN_USER_ID:
            logging.warning(
                "⚠️ ADMIN_USER_ID не задан, уведомление о несохранённом опросе не отправлено"
            )
            return

        lines = [
            "🚨 <b>Инцидент при создании опроса</b>",
            "",
            f"Опрос <b>{escape_html(poll_name)}</b> был отправлен в чат, но не сохранился в БД.",
            "Бот не будет управлять этим опросом после перезапуска.",
            "",
            f"chat_id: <code>{chat_id}</code>",
            f"poll_id: <code>{escape_html(poll_id)}</code>",
            f"poll_message_id: <code>{poll_message_id}</code>",
        ]
        if info_message_id is not None:
            lines.append(f"info_message_id: <code>{info_message_id}</code>")

        try:
            await self._safe_send_message(
                bot,
                chat_id=ADMIN_USER_ID,
                text="\n".join(lines),
                parse_mode="HTML",
                action_name="notify admin about failed poll persistence",
            )
            logging.info(
                "✅ Уведомление об инциденте по опросу '%s' отправлено админу",
                poll_name,
            )
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
            logging.exception(
                "❌ Не удалось отправить админу уведомление о несохранённом опросе '%s'",
                poll_name,
            )

    def get_poll_data(self, poll_id: str) -> PollData | None:
        """Получить данные опроса по ID."""
        return self._poll_data.get(poll_id)

    def has_poll(self, poll_id: str) -> bool:
        """Проверить существование опроса."""
        return poll_id in self._poll_data

    def get_all_polls(self) -> ActivePolls:
        """Получить все активные опросы."""
        return self._poll_data.copy()

    def has_active_polls(self) -> bool:
        """Проверить наличие активных опросов."""
        return len(self._poll_data) > 0

    def get_first_poll(self) -> tuple[str, PollData] | None:
        """Получить первый активный опрос."""
        if not self._poll_data:
            return None
        poll_id = list(self._poll_data.keys())[0]
        return poll_id, self._poll_data[poll_id]

    @staticmethod
    def _format_monthly_option(
        template: PollTemplate,
        *,
        utc_tz: ZoneInfo,
        moscow_tz: ZoneInfo,
    ) -> str:
        """Форматирует подпись опции месячного опроса."""
        name = template["name"]
        game_hour_utc = template["game_hour_utc"]
        game_minute_utc = template["game_minute_utc"]
        dt_utc = datetime(2000, 1, 1, game_hour_utc, game_minute_utc, tzinfo=utc_tz)
        dt_moscow = dt_utc.astimezone(moscow_tz)
        return f"{name} — {dt_moscow.strftime('%H:%M')} МСК"

    def build_regular_poll_spec(self, poll_template_id: int) -> PollCreationSpec | None:
        """Собирает spec обычного опроса из актуальных данных БД."""
        template = next(
            (p for p in get_poll_templates(self._db) if p["id"] == poll_template_id),
            None,
        )
        if template is None:
            logging.warning(
                "⚠️ Шаблон опроса с ID %s не найден, открытие пропущено",
                poll_template_id,
            )
            return None
        if template["enabled"] != 1:
            logging.info(
                "⏸️ Шаблон опроса %s выключен, плановое открытие пропущено",
                poll_template_id,
            )
            return None

        return PollCreationSpec(
            kind="regular",
            poll_name=template["name"],
            question=template["message"],
            options=tuple(POLL_OPTIONS),
            allows_multiple_answers=False,
            subs=tuple(template["subs"]),
            option_poll_names=(),
            poll_template_id=poll_template_id,
            game_date=next_game_moscow(template, datetime.now(UTC)).date().isoformat(),
            place_snapshot=template["place"] or "",
            cost_snapshot=template["cost"],
            cost_per_game_snapshot=template["cost_per_game"],
            target_month_snapshot=None,
        )

    def build_monthly_subscription_poll_spec(
        self, target_month: str | None = None
    ) -> PollCreationSpec | None:
        """Собирает spec месячного опроса из актуальных данных БД."""
        if target_month is not None:
            try:
                parsed_target_month = datetime.strptime(target_month, "%Y-%m")
            except ValueError as error:
                raise ValueError("target_month must use YYYY-MM format") from error
            if parsed_target_month.strftime("%Y-%m") != target_month:
                raise ValueError("target_month must use YYYY-MM format")

        target_month_snapshot = target_month or get_next_month_str(datetime.now(UTC))
        skips = get_game_skips(self._db)
        paid_polls = [
            p
            for p in enabled_paid_polls(get_poll_templates(self._db))
            if monthly_game_schedule(p, target_month_snapshot, skips)[0] > 0
        ]
        if not paid_polls:
            return None

        utc_tz = ZoneInfo("UTC")
        moscow_tz = ZoneInfo("Europe/Moscow")
        options = tuple(
            self._format_monthly_option(poll, utc_tz=utc_tz, moscow_tz=moscow_tz)
            for poll in paid_polls
        ) + ("Смотреть результат",)
        option_poll_names = tuple(poll["name"] for poll in paid_polls) + (None,)

        return PollCreationSpec(
            kind="monthly_subscription",
            poll_name="monthly_subscription",
            question=(
                f"Абонемент на {target_month_snapshot}.\n"
                "Выберите игры для подписки. Можно выбрать несколько вариантов."
            ),
            options=options,
            allows_multiple_answers=True,
            subs=(),
            option_poll_names=option_poll_names,
            poll_template_id=None,
            place_snapshot="",
            cost_snapshot=0,
            cost_per_game_snapshot=0,
            target_month_snapshot=target_month_snapshot,
        )

    async def open_regular_poll(
        self,
        bot: Bot,
        chat_id: int,
        poll_template_id: int,
        bot_enabled: bool,
    ) -> int:
        """Открывает обычный опрос по шаблону из БД."""
        if get_open_game_by_template_id(self._db, poll_template_id) is not None:
            logging.info(
                "ℹ️ Опрос для шаблона %s уже открыт, повторное открытие пропущено",
                poll_template_id,
            )
            return chat_id

        spec = self.build_regular_poll_spec(poll_template_id)
        if spec is None:
            return chat_id
        return await self.send_poll_spec(bot, chat_id, spec, bot_enabled)

    async def open_monthly_subscription_poll(
        self,
        bot: Bot,
        chat_id: int,
        bot_enabled: bool,
        target_month: str | None = None,
    ) -> int:
        """Открывает месячный опрос по актуальным данным БД."""
        if get_open_monthly_game(self._db) is not None:
            logging.info("ℹ️ Месячный опрос уже открыт, повторное открытие пропущено")
            return chat_id

        if (
            target_month is not None
            and get_monthly_game_by_target_month(self._db, target_month) is not None
        ):
            logging.warning(
                "⚠️ Месячный опрос для target_month=%s уже существует, "
                "повторное открытие пропущено",
                target_month,
            )
            return chat_id

        spec = self.build_monthly_subscription_poll_spec(target_month)
        if spec is None:
            logging.info(
                "ℹ️ Платные опросы не найдены, открытие месячного опроса пропущено"
            )
            return chat_id
        return await self.send_poll_spec(bot, chat_id, spec, bot_enabled)

    def persist_state(self) -> None:
        """Сохранить данные опросов, но не задачи обновления Telegram."""
        if self._restore_failed:
            raise StateError(
                POLL_STATE_KEY,
                InvariantViolation("Нельзя сохранять опросы после ошибки восстановления"),
            )
        payload = {
            poll_id: data.model_dump(mode="json", warnings="error")
            for poll_id, data in self._poll_data.items()
        }
        require_state(POLL_STATE_KEY, db2.save_state(self._db, POLL_STATE_KEY, payload))

    def load_persisted_state(self) -> None:
        """Заменить состояние только после успешного чтения всех опросов."""
        # При ошибке даже финальное сохранение не должно затереть исходный кэш.
        self._restore_failed = True
        restored = require_state(POLL_STATE_KEY, _read_poll_state(self._db))
        for data in restored.values():
            if data.kind == "regular":
                data.yes_voters = self._normalize_voter_timestamps(
                    data.yes_voters, data.opened_at
                )
        for poll_id in self._update_tasks:
            self.cancel_update_task(poll_id)
        self._poll_data = restored
        self._update_tasks = dict.fromkeys(restored)
        self._restore_failed = False
        logger.info("Восстановлено опросов: %d", len(restored))

    def refresh_restored_regular_polls(self, bot: Bot) -> None:
        """Планирует обновление UI для восстановленных regular poll."""
        for poll_id, data in self._poll_data.items():
            if data.kind != "regular" or data.info_msg_id is None:
                continue
            self.cancel_update_task(poll_id)
            self.create_update_task(poll_id, bot)

    def clear_all_polls(self) -> None:
        """Очистить все опросы."""
        self._poll_data.clear()
        self._update_tasks.clear()

    def delete_poll(self, poll_id: str) -> None:
        """Удалить опрос по ID."""
        if poll_id in self._poll_data:
            del self._poll_data[poll_id]
        if poll_id in self._update_tasks:
            del self._update_tasks[poll_id]

    def cancel_update_task(self, poll_id: str) -> None:
        """Отменить задачу обновления для опроса."""
        task = self._update_tasks.get(poll_id)
        if task is not None:
            task.cancel()
            logging.debug("Предыдущая задача обновления отменена")

    async def stop_updates(self) -> None:
        """Дожидается отмены отложенных обновлений до закрытия БД."""
        tasks = [task for task in self._update_tasks.values() if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)
        self._update_tasks.clear()

    def create_update_task(self, poll_id: str, bot: Bot) -> None:
        """Создать задачу обновления списка игроков для опроса."""
        self._update_tasks[poll_id] = asyncio.create_task(
            self._update_players_list(bot, poll_id)
        )
        logging.debug(
            "Создана новая задача отложенного обновления "
            f"({PLAYERS_LIST_UPDATE_DELAY_SECONDS} сек)"
        )

    @staticmethod
    def _normalize_voter_timestamps(
        voters: list[VoterInfo], opened_at: str
    ) -> list[VoterInfo]:
        """Заполняет voted_at для legacy-голосов, если поле ещё пустое."""
        normalized: list[VoterInfo] = []
        for voter in voters:
            if voter.voted_at:
                normalized.append(voter)
                continue
            normalized.append(voter.model_copy(update={"voted_at": opened_at}))
        return normalized

    def _build_regular_roster(self, data: PollData) -> PollRoster:
        """Возвращает единый состав regular-опроса и нормализует legacy-состояние."""
        normalized_voters = self._normalize_voter_timestamps(
            data.yes_voters, data.opened_at
        )
        if normalized_voters != data.yes_voters:
            data.yes_voters = normalized_voters
        return build_regular_poll_roster(self._db, data)

    def _format_roster_entry_name(self, entry: Any) -> str:
        player = get_player_info(self._db, entry.player_id)
        if player is None:
            return escape_html(entry.rendered_name)

        username = normalize_telegram_username(player.get("name"))
        if username:
            return escape_html(entry.rendered_name)

        return format_player_link(
            {
                "id": entry.player_id,
                "name": None,
                "fullname": entry.rendered_name,
            },
            entry.player_id,
        )

    def _format_roster_lines(self, entries: list[Any]) -> str:
        return "\n".join(
            f"{index}) {self._format_roster_entry_name(entry)}"
            for index, entry in enumerate(entries, start=1)
        )

    def _format_roster_lines_with_balances(
        self, entries: list[Any], charge_by_player: dict[int, dict[str, Any]]
    ) -> str:
        return "\n".join(
            f"{index}) {self._format_roster_entry_with_balance(entry, charge_by_player)}"
            for index, entry in enumerate(entries, start=1)
        )

    def _format_roster_entry_with_balance(
        self, entry: Any, charge_by_player: dict[int, dict[str, Any]]
    ) -> str:
        name = self._format_roster_entry_name(entry)
        balance = self._get_final_balance_for_entry(entry, charge_by_player)
        return f"{name} ({balance}₽)"

    def _get_final_balance_for_entry(
        self, entry: Any, charge_by_player: dict[int, dict[str, Any]]
    ) -> int:
        charge = charge_by_player.get(int(entry.player_id), {})
        balance_after = charge.get("balance_after")
        if balance_after is not None:
            return int(balance_after)

        player = get_player_balance(self._db, entry.player_id)
        if player is None:
            return 0
        return int(player.get("balance", 0) or 0)

    def _build_live_roster_text(self, roster: PollRoster) -> str:
        """Строит промежуточный текст списка игроков из готового состава."""
        if roster.total == 0:
            return self._append_roster_legend("⏳ Идёт сбор голосов...")

        if roster.total < MIN_PLAYERS:
            text = (
                f"⏳ <b>Идёт сбор голосов:</b> {roster.total}/{MIN_PLAYERS}\n\n"
                "<b>Проголосовали:</b>\n"
                f"{self._format_roster_lines(roster.entries)}"
            )
        elif not roster.reserve_entries and not roster.booked_entries:
            text = "✅ <b>Список игроков:</b>\n"
            text += self._format_roster_lines(roster.main_entries)
        elif not roster.booked_entries:
            text = "✅ <b>Список игроков:</b>\n"
            text += self._format_roster_lines(roster.main_entries)
            text += "\n\n🕗 <b>Запасные игроки:</b>\n"
            text += self._format_roster_lines(roster.reserve_entries)
        else:
            text = "✅ <b>Список игроков:</b>\n"
            text += self._format_roster_lines(roster.main_entries)
            text += "\n\n🕗 <b>Запасные игроки:</b>\n"
            text += self._format_roster_lines(roster.reserve_entries)
            text += "\n\n🎫 <b>Лист ожидания:</b>\n"
            text += self._format_roster_lines(roster.booked_entries)

        return self._append_roster_legend(text)

    def _build_final_roster_text(
        self, roster: PollRoster, charge_rows: list[dict[str, Any]]
    ) -> str:
        """Строит финальный текст regular-опроса из готового состава."""
        if roster.total == 0:
            return "📊 <b>Голосование завершено</b>\n\nНикто не записался."

        charge_by_player = {int(row["player_id"]): row for row in charge_rows}

        if roster.total < MIN_PLAYERS:
            text = (
                f"📊 <b>Голосование завершено:</b> {roster.total}/{MIN_PLAYERS}\n\n"
                "<b>Записались:</b>\n"
                f"{self._format_roster_lines_with_balances(roster.entries, charge_by_player)}"
                "\n\n⚠️ <b>Не хватает игроков!</b>"
            )
        elif not roster.reserve_entries and not roster.booked_entries:
            text = (
                "📊 <b>Голосование завершено</b> ✅\n\n"
                f"<b>Основной состав ({len(roster.main_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.main_entries, charge_by_player)}"
            )
        elif not roster.booked_entries:
            text = (
                "📊 <b>Голосование завершено</b> ✅\n\n"
                f"<b>Основной состав ({len(roster.main_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.main_entries, charge_by_player)}"
                f"\n\n🕗 <b>Запасные ({len(roster.reserve_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.reserve_entries, charge_by_player)}"
            )
        else:
            text = (
                "📊 <b>Голосование завершено</b> ✅\n\n"
                f"<b>Основной состав ({len(roster.main_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.main_entries, charge_by_player)}"
                f"\n\n🕗 <b>Запасные ({len(roster.reserve_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.reserve_entries, charge_by_player)}"
                f"\n\n🎫 <b>Лист ожидания ({len(roster.booked_entries)}):</b>\n"
                f"{self._format_roster_lines_with_balances(roster.booked_entries, charge_by_player)}"
                "\n\n⚠️ <b>Превышен лимит игроков!</b>\n"
                "Игроков в листе ожидания просим остаться дома и не нарушать правила."
            )

        return self._append_roster_legend(text)

    @staticmethod
    def _append_roster_legend(text: str) -> str:
        return text + "\n\n⭐️ — абонемент\n🏐 — донат на мяч\n🙋 — гость"

    def _get_single_game_cost(self, poll_name: str) -> int:
        poll_templates = get_poll_templates(self._db)
        poll_config = next((p for p in poll_templates if p["name"] == poll_name), None)
        if poll_config is None:
            return 0
        return poll_config["cost"]

    @staticmethod
    def _format_charge_summary(charge_rows: list[dict[str, Any]], cost: int) -> str:
        """Форматирует финансовый блок для финального сообщения regular-опроса."""
        if cost <= 0:
            return ""

        charged_rows = [
            row
            for row in charge_rows
            if row.get("charge_source") == "single_game"
            and int(row.get("charged_amount", 0) or 0) > 0
        ]
        total_charged = sum(
            int(row.get("charged_amount", 0) or 0) for row in charged_rows
        )
        return (
            f"💰 <b>Стоимость разового посещения:</b> {cost}₽\n"
            f"<b>Итого списано:</b> {total_charged}₽"
        )

    def update_voters(
        self,
        poll_id: str,
        user_id: int,
        user_name: str,
        update_id: int,
        voted_at: str,
        voted_yes: bool,
        is_guest: bool = False,
    ) -> list[VoterInfo]:
        """
        Обновить raw-список голосующих.

        Args:
            poll_id: ID опроса
            user_id: ID пользователя
            user_name: Имя пользователя
            update_id: ID обновления
            voted_at: Время голоса в UTC ISO-формате
            voted_yes: Проголосовал ли "Да"

        Returns:
            Обновлённый raw-список голосующих
        """
        if poll_id not in self._poll_data:
            return []

        data = self._poll_data[poll_id]

        # Удаляем пользователя, если был
        data.yes_voters = [v for v in data.yes_voters if v.id != user_id]
        if voted_yes:
            data.yes_voters.append(
                VoterInfo(
                    id=user_id,
                    name=user_name,
                    update_id=update_id,
                    voted_at=voted_at,
                    is_guest=is_guest,
                )
            )
        return data.yes_voters

    async def send_poll_spec(
        self,
        bot: Bot,
        chat_id: int,
        spec: PollCreationSpec,
        bot_enabled: bool,
    ) -> int:
        """
        Отправка готового spec опроса в чат.

        Args:
            bot: Экземпляр бота
            chat_id: ID чата для отправки
            spec: Готовый payload и снапшоты опроса
            bot_enabled: Флаг включения бота

        Returns:
            Новый chat_id (может измениться при миграции группы)
        """
        poll_name = spec.poll_name
        question = spec.question

        if not bot_enabled:
            logging.info(f"⏸️ Бот выключен, опрос '{poll_name}' не создан")
            return chat_id

        logging.info(f"📋 Создание опроса '{poll_name}' в чате {chat_id}")
        logging.debug(f"  Вопрос: {question}")
        import typing

        from aiogram.types import InputPollOption

        poll_options = list(spec.options)
        logging.debug(f"  Опции: {poll_options}")
        logging.debug(f"  Подписчиков: {len(spec.subs)}")

        try:

            @retry_async((TelegramNetworkError, asyncio.TimeoutError, OSError))
            async def send_poll_with_retry():
                return await bot.send_poll(
                    chat_id=chat_id,
                    question=question,
                    options=typing.cast(list[InputPollOption | str], poll_options),
                    is_anonymous=False,
                    allows_multiple_answers=spec.allows_multiple_answers,
                )

            poll_message = await send_poll_with_retry()
            logging.debug(
                f"✅ Опрос успешно отправлен, message_id={poll_message.message_id}"
            )
        except TelegramMigrateToChat as e:
            new_chat_id: int = e.migrate_to_chat_id
            logging.warning(
                f"🔄 Группа мигрирована в супергруппу при создании опроса '{poll_name}'. "
                f"Старый ID: {chat_id}, Новый ID: {new_chat_id}"
            )
            save_error_dump(e, poll_name, question, chat_id)

            try:
                error_msg: str = (
                    f'❌ *Ошибка при создании опроса "{poll_name}"*\n\n'
                    f"Группа была мигрирована в супергруппу.\n"
                    f"Новый ID чата: `{new_chat_id}`"
                )
                await self._safe_send_message(
                    bot,
                    chat_id=new_chat_id,
                    text=error_msg,
                    parse_mode="Markdown",
                    action_name="notify migration",
                )
                logging.debug(
                    f"✅ Уведомление о миграции отправлено в новый чат {new_chat_id}"
                )
            except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
                logging.exception(
                    f"❌ Не удалось отправить уведомление о миграции в чат {new_chat_id}"
                )

            return new_chat_id

        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError, ValueError) as e:
            logging.exception(
                f"❌ Критическая ошибка при создании опроса '{poll_name}' в чате {chat_id}. "
                f"Проверьте права бота и корректность chat_id."
            )
            save_error_dump(e, poll_name, question, chat_id)

            try:
                error_msg = (
                    f'❌ <b>Ошибка при создании опроса "{escape_html(poll_name)}"</b>\n\n'
                    f"chat_id: <code>{chat_id}</code>\n"
                    f"Ошибка Telegram: <code>{escape_html(str(e))}</code>\n\n"
                    "Проверьте, что бот добавлен в этот чат и видит его."
                )
                await self._safe_send_message(
                    bot,
                    chat_id=ADMIN_USER_ID,
                    text=error_msg,
                    parse_mode="HTML",
                    action_name="notify admin about poll creation error",
                )
                logging.debug("✅ Уведомление об ошибке отправлено админу")
            except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
                logging.exception(
                    "❌ Не удалось отправить админу уведомление об ошибке "
                    f"создания опроса в чат {chat_id}"
                )

            return chat_id

        # Отправляем информационное сообщение
        info_message = None
        try:
            logging.debug("Отправка информационного сообщения...")

            info_message = await self._safe_send_message(
                bot,
                chat_id=chat_id,
                text="⏳ Идёт сбор голосов...",
                action_name="send poll info message",
            )
            logging.debug(
                f"✅ Информационное сообщение отправлено, message_id={info_message.message_id if info_message else 'unknown'}"
            )
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
            logging.exception(
                f"❌ Не удалось отправить информационное сообщение для опроса '{poll_name}'"
            )

        # Закрепляем опрос
        try:
            logging.debug(
                f"Закрепление опроса (message_id={poll_message.message_id})..."
            )

            @retry_async(
                (TelegramNetworkError, asyncio.TimeoutError, OSError), tries=3, delay=2
            )
            async def pin_with_retry():
                await bot.pin_chat_message(
                    chat_id=chat_id, message_id=poll_message.message_id
                )

            await pin_with_retry()
            logging.debug("✅ Опрос успешно закреплен")
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError) as e:
            logging.exception(
                f"⚠️ Не удалось закрепить опрос '{poll_name}' (message_id={poll_message.message_id}): {e}. "
                f"Возможно, у бота нет прав на закрепление сообщений."
            )

        # Сохраняем данные опроса
        if poll_message.poll is None:
            logging.error(
                f"❌ Опрос '{poll_name}' создан, но poll объект отсутствует в ответе Telegram API. "
                f"Это неожиданная ошибка API."
            )
            return chat_id

        opened_dt = datetime.now(UTC)
        opened_at = opened_dt.isoformat()

        if not create_game(
            self._db,
            poll_id=poll_message.poll.id,
            kind=spec.kind,
            status="open",
            poll_template_id=spec.poll_template_id,
            poll_name_snapshot=poll_name,
            question_snapshot=question,
            chat_id=chat_id,
            poll_message_id=poll_message.message_id,
            info_message_id=info_message.message_id if info_message else None,
            opened_at=opened_at,
            game_date=spec.game_date,
            place_snapshot=spec.place_snapshot,
            cost_snapshot=spec.cost_snapshot,
            cost_per_game_snapshot=spec.cost_per_game_snapshot,
            target_month_snapshot=spec.target_month_snapshot,
            options=poll_options,
            option_poll_names=list(spec.option_poll_names),
        ):
            # Критическая ошибка: опрос в Telegram создан, но запись в БД не удалась
            logging.error(
                f"❌ КРИТИЧЕСКАЯ ОШИБКА: Опрос '{poll_name}' создан в Telegram, "
                f"но запись в БД не удалась! poll_id={poll_message.poll.id}. "
                f"Опрос будет потерян при перезапуске бота."
            )
            await self._notify_admin_failed_poll_persistence(
                bot,
                chat_id=chat_id,
                poll_name=poll_name,
                poll_id=poll_message.poll.id,
                poll_message_id=poll_message.message_id,
                info_message_id=info_message.message_id if info_message else None,
            )
            # Не создаём PollData, чтобы бот не управлял несохранённым опросом
            return chat_id

        update_game_info_message(
            self._db,
            poll_message.poll.id,
            info_message_id=info_message.message_id if info_message else None,
            last_info_text="⏳ Идёт сбор голосов...",
        )

        self._poll_data[poll_message.poll.id] = PollData(
            kind=spec.kind,
            status="open",
            poll_template_id=spec.poll_template_id,
            poll_name_snapshot=poll_name,
            question_snapshot=question,
            opened_at=opened_at,
            game_date=spec.game_date,
            chat_id=chat_id,
            poll_msg_id=poll_message.message_id,
            info_msg_id=info_message.message_id if info_message else None,
            final_message_id=None,
            yes_voters=[],
            last_message_text="⏳ Идёт сбор голосов...",
            subs=list(spec.subs),
            options=poll_options,
            option_poll_names=list(spec.option_poll_names),
            target_month=spec.target_month_snapshot,
        )
        self._update_tasks[poll_message.poll.id] = None
        self.persist_state()
        # /cancel_game мог прийти, пока Telegram создавал опрос и сообщение с составом.
        if await self._cancel_if_skipped(bot, self._poll_data[poll_message.poll.id]):
            return chat_id

        logging.info(
            f"✅ Опрос '{poll_name}' успешно создан! "
            f"poll_id={poll_message.poll.id}, chat_id={chat_id}, "
            f"poll_msg_id={poll_message.message_id}, "
            f"info_msg_id={info_message.message_id if info_message else 'None'}"
        )
        return chat_id

    async def _update_players_list(self, bot: Bot, poll_id: str) -> None:
        """Обновить список игроков с настраиваемой задержкой."""
        logging.debug(
            "Задержка "
            f"{PLAYERS_LIST_UPDATE_DELAY_SECONDS} секунд перед обновлением "
            f"списка игроков для опроса {poll_id}..."
        )
        await asyncio.sleep(PLAYERS_LIST_UPDATE_DELAY_SECONDS)

        if poll_id not in self._poll_data:
            logging.debug(f"Опрос {poll_id} больше не существует, отмена обновления")
            return

        data = self._poll_data[poll_id]
        roster = self._build_regular_roster(data)
        text = self._build_live_roster_text(roster)

        info_msg_id = data.info_msg_id
        if info_msg_id is None:
            logging.warning(
                f"⚠️ info_msg_id отсутствует для опроса {poll_id}, невозможно обновить список игроков. "
                f"Возможно, информационное сообщение не было отправлено."
            )
            self._update_tasks[poll_id] = None
            self.persist_state()
            return

        if text == data.last_message_text:
            logging.debug(
                f"Текст сообщения не изменился для опроса {poll_id}, пропускаем обновление"
            )
        else:
            try:
                logging.debug(
                    f"Обновление информационного сообщения для опроса {poll_id}..."
                )

                @retry_async(
                    (TelegramNetworkError, asyncio.TimeoutError, OSError),
                    tries=3,
                    delay=2,
                )
                async def edit_with_retry():
                    await bot.edit_message_text(
                        chat_id=data.chat_id,
                        message_id=info_msg_id,
                        text=text,
                        parse_mode="HTML",
                    )

                await edit_with_retry()
                data.last_message_text = text
                update_game_last_info_text(self._db, poll_id, text)
                main_count = len(roster.main_entries)
                reserve_count = len(roster.reserve_entries)
                booked_count = len(roster.booked_entries)
                logging.info(
                    f"✅ Список игроков обновлен для опроса {poll_id}: {roster.total} человек "
                    f"(основных: {main_count}, запасных: {reserve_count}, в листе ожидания: {booked_count})"
                )
            except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
                logging.exception(
                    f"❌ Не удалось отредактировать информационное сообщение для опроса {poll_id} "
                    f"(chat_id={data.chat_id}, message_id={info_msg_id}). "
                    f"Проверьте права бота и существование сообщения."
                )

        self._update_tasks[poll_id] = None
        self.persist_state()

    @staticmethod
    async def _stop_telegram_poll(bot: Bot, chat_id: int, message_id: int) -> bool:
        try:
            result = await call_with_network_retry(
                lambda: bot.stop_poll(chat_id=chat_id, message_id=message_id),
                action_name="stop poll",
                exceptions=(TelegramNetworkError, asyncio.TimeoutError, OSError),
            )
            return result is not None
        except TelegramAPIError as error:
            if any(
                reason in error.message
                for reason in (
                    "message with poll to stop not found",
                    "poll has already been closed",
                )
            ):
                return True
            logger.exception("Ошибка остановки опроса %s", message_id)
            return False

    @staticmethod
    async def _delete_roster_message(bot: Bot, chat_id: int, message_id: int) -> bool:
        try:
            result = await call_with_network_retry(
                lambda: bot.delete_message(chat_id=chat_id, message_id=message_id),
                action_name="delete roster message",
                exceptions=(TelegramNetworkError, asyncio.TimeoutError, OSError),
            )
            return bool(result)
        except TelegramAPIError as error:
            if "message to delete not found" in error.message:
                return True
            logger.exception("Ошибка удаления состава %s", message_id)
            return False

    async def _cancel_if_skipped(self, bot: Bot, data: PollData) -> bool:
        if (
            data.kind != "regular"
            or not data.game_date
            or data.poll_template_id is None
        ):
            return False
        if not is_game_skipped(
            date.fromisoformat(data.game_date),
            data.poll_template_id,
            get_game_skips(self._db),
        ):
            return False
        await self.cancel_skipped_games(bot, data.game_date, data.poll_template_id)
        return True

    async def cancel_skipped_games(
        self, bot: Bot, game_date: str, hall_id: int | None
    ) -> list[str]:
        """Отменяет только игры на указанную дату. Возвращает пояснения для администратора."""
        notes = []
        cancelled = []
        # Сначала исключаем ВСЕ затронутые опросы из расчёта, до первого await.
        for game in get_regular_games_for_date(self._db, game_date, hall_id):
            poll_id = game["poll_id"]
            name = game["poll_name_snapshot"]
            data = self.get_poll_data(poll_id)
            if game["status"] == "closed" or (data and data.status == "closing"):
                notes.append(
                    f"⚠️ {name}: опрос уже закрыт или идёт расчёт. Автоматического возврата нет."
                )
                continue
            if not close_game(
                self._db,
                poll_id, status="cancelled", closed_at=datetime.now(UTC).isoformat()
            ):
                notes.append(f"⚠️ {name}: не удалось подтвердить отмену опроса в базе.")
                continue
            self.cancel_update_task(poll_id)
            self.delete_poll(poll_id)
            cancelled.append(game)

        if cancelled:
            self.persist_state()
            notes.append(f"Отменено игр без списания: {len(cancelled)}.")
        for game in cancelled:
            notes.extend(await self._announce_cancelled_game(bot, game))
        return notes

    async def _announce_cancelled_game(
        self, bot: Bot, game: dict[str, Any]
    ) -> list[str]:
        chat_id = game["chat_id"]
        name = game["poll_name_snapshot"]
        notes = []
        stopped = await self._stop_telegram_poll(bot, chat_id, game["poll_message_id"])
        if not stopped:
            notes.append(f"⚠️ {name}: проверьте остановку опроса в Telegram.")
        info_id = game["info_message_id"]
        if info_id and not await self._delete_roster_message(bot, chat_id, info_id):
            notes.append(f"⚠️ {name}: не удалось удалить список игроков.")

        when = date.fromisoformat(game["game_date"]).strftime("%d.%m.%Y")
        if game["game_hour_utc"] is not None:
            hour = (game["game_hour_utc"] + 3) % 24
            when += f" в {hour:02d}:{game['game_minute_utc']:02d} МСК"
        status = (
            "Голосование остановлено." if stopped else "Голоса больше не учитываются."
        )
        try:
            message = await self._safe_send_message(
                bot,
                chat_id=chat_id,
                text=(
                    f"🚫 <b>Игра отменена</b>\n\n🏐 {escape_html(name)}\n📅 {when}\n\n"
                    f"{status}\nСредства с игроков не списаны."
                ),
                parse_mode="HTML",
                action_name="announce cancelled game",
            )
        except TelegramAPIError:
            logger.exception("Не удалось сообщить об отмене игры %s", game["poll_id"])
            message = None
        if message is None:
            notes.append(f"⚠️ {name}: сообщите игрокам об отмене вручную.")
        return notes

    async def close_poll(self, bot: Bot, poll_id: str) -> bool:
        """
        Закрыть активный опрос. False означает, что финализация не выполнена.

        Args:
            bot: Экземпляр бота
            poll_id: ID опроса Telegram
        """
        logging.info(f"🔒 Начало процедуры закрытия опроса poll_id='{poll_id}'...")

        data = self.get_poll_data(poll_id)
        if data is None:
            game = get_game(self._db, poll_id)
            if game is None or str(game.get("status")) != "open":
                logging.info(f"⚠️ Нет активного опроса для закрытия poll_id={poll_id}")
                return False
            logging.warning(
                f"⚠️ Игра poll_id={poll_id} есть в БД, но отсутствует в памяти. Закрытие пропущено."
            )
            return False

        poll_name = data.poll_name_snapshot or poll_id
        logging.debug(f"Закрываем опрос: poll_id={poll_id}, chat_id={data.chat_id}")
        backup_reason = (
            "monthly_poll_finalize"
            if data.kind == "monthly_subscription"
            else "daily_poll_finalize"
        )
        create_backup(self._db, backup_reason)

        if await self._cancel_if_skipped(bot, data):
            return False
        await self._stop_telegram_poll(bot, data.chat_id, data.poll_msg_id)
        # Пока Telegram отвечал, /cancel_game мог убрать опрос из активных.
        if self.get_poll_data(poll_id) is not data or data.status != "open":
            return False

        if data.kind == "monthly_subscription":
            if not await self._close_monthly_subscription_poll(bot, poll_id, poll_name, data):
                return False
            logging.debug(f"Очистка данных опроса {poll_id}...")
            self.delete_poll(poll_id)
            self.persist_state()
            logging.info(
                f"✅ Опрос '{poll_name}' (poll_id={poll_id}) успешно закрыт, данные очищены"
            )
            return True

        roster = self._build_regular_roster(data)
        # С этого момента нельзя обещать отмену: до отправки отчёта уже проходят списания.
        data.status = "closing"

        # Обработка списания средств для платных залов
        charge_rows = await self._process_payment_deduction(bot, poll_name, roster)

        final_text = self._build_final_roster_text(roster, charge_rows)
        single_game_cost = self._get_single_game_cost(poll_name)
        charge_summary = self._format_charge_summary(charge_rows, single_game_cost)
        if charge_summary:
            final_text += f"\n\n{charge_summary}"

        # Добавляем реквизиты для перевода
        payment_lines = [
            line
            for line in (
                escape_html(PAYMENT_NAME),
                escape_html(PAYMENT_BANK),
                escape_html(PAYMENT_PHONE),
            )
            if line
        ]
        if payment_lines:
            final_text += "\n\n<b>Реквизиты для перевода:</b>\n"
            final_text += "\n".join(payment_lines)

        # Отправляем финальный список новым сообщением с ответом на голосовалку
        info_msg_id = data.info_msg_id
        final_message_id: int | None = None
        try:
            logging.debug(
                f"Отправка финального списка новым сообщением для опроса '{poll_name}'..."
            )

            final_message = await self._safe_send_message(
                bot,
                chat_id=data.chat_id,
                reply_to_message_id=data.poll_msg_id,
                text=final_text,
                parse_mode="HTML",
                action_name="send final poll roster",
            )
            if final_message is None:
                from aiogram.methods import SendMessage

                raise TelegramNetworkError(
                    method=SendMessage(chat_id=data.chat_id, text=final_text),
                    message="final poll roster send failed",
                )
            final_message_id = final_message.message_id
            data.final_message_id = final_message_id
            main_count = len(roster.main_entries)
            reserve_count = len(roster.reserve_entries)
            booked_count = len(roster.booked_entries)
            logging.info(
                f"✅ Финальный список отправлен новым сообщением для '{poll_name}': "
                f"{roster.total} участников (основных: {main_count}, "
                f"запасных: {reserve_count}, в листе ожидания: {booked_count})"
            )

            if info_msg_id:
                await self._delete_roster_message(bot, data.chat_id, info_msg_id)
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
            logging.exception(
                f"❌ Не удалось отправить финальный список для '{poll_name}' "
                f"(chat_id={data.chat_id}, reply_to={data.poll_msg_id})"
            )

        participant_rows: list[dict[str, Any]] = []
        charge_by_player = {int(row["player_id"]): row for row in charge_rows}
        for entry in roster.entries:
            charge = charge_by_player.get(entry.player_id, {})
            participant_rows.append(
                {
                    "player_id": entry.player_id,
                    "roster_bucket": entry.roster_bucket,
                    "sort_order": entry.sort_order,
                    "is_subscriber": bool(
                        charge.get("is_subscriber", entry.is_subscriber)
                    ),
                    "is_guest": bool(charge.get("is_guest", entry.is_guest)),
                    "guest_free_reason": str(
                        charge.get(
                            "guest_free_reason",
                            entry.guest_free_reason or "none",
                        )
                    ),
                    "charged_amount": int(charge.get("charged_amount", 0) or 0),
                    "charge_source": str(charge.get("charge_source", "none")),
                    "balance_before": charge.get("balance_before"),
                    "balance_after": charge.get("balance_after"),
                }
            )
        if participant_rows:
            save_game_participants(self._db, poll_id, participant_rows)

        close_game(
            self._db,
            poll_id,
            status="closed",
            closed_at=datetime.now(UTC).isoformat(),
            final_message_id=final_message_id,
        )

        # Очищаем данные опроса
        logging.debug(f"Очистка данных опроса {poll_id}...")
        self.delete_poll(poll_id)
        self.persist_state()
        logging.info(
            f"✅ Опрос '{poll_name}' (poll_id={poll_id}) успешно закрыт, данные очищены"
        )

        return True

    async def _close_monthly_subscription_poll(
        self, bot: Bot, poll_id: str, poll_name: str, data: PollData
    ) -> bool:
        """Закрыть месячный опрос, записать подписчиков и рассчитать стоимость абонемента."""
        try:
            # Старый poll_state допустим только при успешном чтении пустой таблицы.
            # При ошибке оставляем опрос для повторной обработки после сверки.
            votes = load_monthly_votes(self._db, poll_id) or data.monthly_votes
            votes_by_poll = _group_monthly_votes(votes, data.option_poll_names)
        except (ValueError, sqlite3.Error):
            logger.exception("Ошибка чтения голосов %s: расчёт абонемента остановлен", poll_id)
            return False
        data.monthly_votes = votes
        offered_names = {name for name in data.option_poll_names if name is not None}
        paid_polls = [
            p
            for p in enabled_paid_polls(get_poll_templates(self._db))
            if p["name"] in offered_names
        ]
        # --- Расчёт стоимости абонемента ---
        total_voters = len(data.monthly_votes)
        target_month = self._resolve_target_month(data)
        fund_balance = get_fund_balance(self._db)
        single_game_income_stats = get_single_game_income_stats(
            self._db,
            months_back=SINGLE_GAME_STATS_MONTHS_BACK,
            before_month=target_month,
        )

        result = calculate_subscription(
            paid_polls,
            votes_by_poll,
            target_month,
            fund_balance,
            single_game_income_stats,
            game_skips=get_game_skips(self._db),
        )
        # За время голосования у зала могли отменить все игры месяца.
        billed_ids = {h.poll_template_id for h in result.paid_polls}
        for template in paid_polls:
            template["subs"] = (
                sorted(votes_by_poll.get(template["name"], set()))
                if template["id"] in billed_ids
                else []
            )
            save_poll_template(self._db, template)

        # Касса не меняется при закрытии опроса — уменьшается только при оплате залов

        # Применяем списания к БД
        charged_subscribers = self._apply_subscription_charges(result, target_month)

        # --- Формируем и отправляем итоговое сообщение ---
        summary_text = self._format_hall_summary(result)
        final_text = self._format_subscription_report(
            total_voters,
            summary_text,
            charged_subscribers,
            fund_balance,
            result,
        )

        final_message_id: int | None = None
        try:
            try:
                final_message = await self._safe_send_message(
                    bot,
                    chat_id=data.chat_id,
                    reply_to_message_id=data.poll_msg_id,
                    text=final_text,
                    parse_mode="HTML",
                    action_name="send monthly final report with reply",
                )
            except TelegramBadRequest as e:
                if "message to be replied not found" not in e.message:
                    raise

                logging.warning(
                    "⚠️ Сообщение для ответа не найдено, отправляем новым сообщением"
                )
                final_message = await self._safe_send_message(
                    bot,
                    chat_id=data.chat_id,
                    text=final_text,
                    parse_mode="HTML",
                    action_name="send monthly final report without reply",
                )

            if final_message is None:
                from aiogram.methods import SendMessage

                raise TelegramNetworkError(
                    method=SendMessage(chat_id=data.chat_id, text=final_text),
                    message="monthly final report send failed",
                )
            final_message_id = final_message.message_id
            data.final_message_id = final_message_id
            logging.info(
                f"✅ Итоги голосования за абонемент отправлены для '{poll_name}'"
            )
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
            logging.exception(
                f"❌ Не удалось отправить итоги голосования для '{poll_name}'"
            )

        # Отправляем подробный отчёт админу
        if ADMIN_USER_ID and charged_subscribers:
            admin_report = self._format_admin_subscription_report(
                target_month,
                summary_text,
                charged_subscribers,
                fund_balance,
                result,
            )

            try:
                if ADMIN_USER_ID is not None:
                    await self._safe_send_message(
                        bot,
                        chat_id=ADMIN_USER_ID,
                        text=admin_report,
                        parse_mode="HTML",
                        action_name="send monthly admin report",
                    )
                logging.info("✅ Отчёт по абонементам отправлен админу")
            except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
                logging.exception("❌ Не удалось отправить отчёт по абонементам админу")

        close_game(
            self._db,
            poll_id,
            status="closed",
            closed_at=datetime.now(UTC).isoformat(),
            final_message_id=final_message_id,
        )
        return True

    @staticmethod
    def _resolve_target_month(data: PollData) -> str:
        """Определяет месяц абонемента, зафиксированный при открытии опроса."""
        if data.target_month:
            return data.target_month
        if data.opened_at:
            try:
                opened_dt = datetime.fromisoformat(str(data.opened_at))
                return get_next_month_str(opened_dt)
            except ValueError:
                pass
        return get_next_month_str(datetime.now(UTC))

    # ── Вспомогательные методы для абонемента ────────────────────────────────

    def _apply_subscription_charges(
        self, result: SubscriptionResult, month: str
    ) -> list[dict[str, Any]]:
        """Применяет списания к БД и возвращает список данных для отчёта."""
        charged: list[dict[str, Any]] = []
        halls = {hall.name: hall for hall in result.paid_polls}
        for charge in result.subscriber_charges:
            ensure_player(self._db, charge.user_id)
            player_data = get_player_balance(self._db, charge.user_id)
            old_balance = player_data.get("balance", 0) if player_data else 0

            # Фиксируем состав комбо и знаменатель расчёта до последующих отмен.
            snapshot = {
                str(halls[name].poll_template_id): {
                    "games": halls[name].games_in_month,
                    "excluded": halls[name].skipped_dates,
                }
                for name in charge.halls
            }
            halls_str = ", ".join(charge.halls)
            if not update_player_and_transaction_atomic(
                self._db,
                charge.user_id,
                -charge.total,
                f"Абонемент: {halls_str} ({month})",
                subscription_json=json.dumps(snapshot),
            ):
                logger.error("Не удалось записать абонемент игрока %s", charge.user_id)
                continue
            new_balance = old_balance - charge.total

            player_name = ""
            if player_data:
                player_name = (
                    player_data.get("fullname")
                    or player_data.get("name")
                    or f"ID: {charge.user_id}"
                )
            else:
                player_name = f"ID: {charge.user_id}"

            charged.append(
                {
                    "user_id": charge.user_id,
                    "name": player_name,
                    "username": player_data.get("name") if player_data else None,
                    "fullname": player_data.get("fullname") if player_data else None,
                    "halls": charge.halls,
                    "amount": charge.total,
                    "old_balance": old_balance,
                    "new_balance": new_balance,
                }
            )
        return charged

    @staticmethod
    def _format_hall_summary(result: SubscriptionResult) -> str:
        """Форматирует разбивку по залам в HTML."""
        lines: list[str] = []
        for h in result.paid_polls:
            if h.monthly_rent > 0 and h.num_subs > 0:
                lines.append(
                    f"• {escape_html(h.name)}: {h.cost_per_game} ₽ × {h.games_in_month} = {h.monthly_rent} ₽, "
                    f"подписчиков: {h.num_subs}"
                )
            elif h.monthly_rent > 0:
                lines.append(
                    f"• {escape_html(h.name)}: {h.cost_per_game} ₽ × {h.games_in_month} = {h.monthly_rent} ₽ — "
                    f"<b>нет подписчиков</b>"
                )
            if h.skipped_dates:
                lines.append(f"  Отменены игры: {', '.join(h.skipped_dates)}")
        if result.paid_polls and result.price_per_hall > 0:
            lines.append(f"\n💰 Абонемент на 1 зал: <b>{result.price_per_hall} ₽</b>")
            tier_prices = result.tier_prices or {
                1: result.price_per_hall,
                2: result.combo_price,
            }
            for hall_count in sorted(tier_prices):
                if not 2 <= hall_count <= len(result.paid_polls):
                    continue
                halls_label = PollService._format_halls_count(hall_count)
                lines.append(
                    f"💰 Комбо ({hall_count} {halls_label}): "
                    f"<b>{tier_prices[hall_count]} ₽</b>"
                )
        if result.expected_singles_income > 0:
            lines.append(
                f"📈 Ожидаемый доход с разовых: {result.expected_singles_income} ₽"
            )
        return "\n".join(lines) if lines else "Платные игры не найдены."

    @staticmethod
    def _format_halls_count(count: int) -> str:
        """Возвращает русскую форму слова «зал» для счётчика."""
        if count % 10 == 1 and count % 100 != 11:
            return "зал"
        if count % 10 in {2, 3, 4} and count % 100 not in {12, 13, 14}:
            return "зала"
        return "залов"

    @staticmethod
    def _format_subscription_report(
        total_voters: int,
        summary_text: str,
        charged_subscribers: list[dict[str, Any]],
        fund_balance: int,
        result: SubscriptionResult | None = None,
    ) -> str:
        """Форматирует итоговое сообщение для группового чата."""
        sorted_subscribers = sorted(
            charged_subscribers,
            key=lambda sub: str(sub.get("name", "")).casefold(),
        )
        total_due = sum(
            max(int(sub["amount"]) - int(sub["old_balance"]), 0)
            for sub in sorted_subscribers
        )
        text = (
            "📊 <b>Голосование за абонемент завершено</b>\n\n"
            f"Проголосовали: {total_voters}\n\n"
            f"<b>Расчёт абонемента:</b>\n{summary_text}\n"
        )
        if sorted_subscribers:
            text += "\n<b>К оплате с учётом текущего баланса:</b>\n"
            for i, sub in enumerate(sorted_subscribers, 1):
                amount_due = max(int(sub["amount"]) - int(sub["old_balance"]), 0)
                player_link = format_player_link(
                    {
                        "id": sub.get("user_id"),
                        "name": sub.get("username"),
                        "fullname": sub.get("fullname") or sub.get("name"),
                    },
                    user_id=sub.get("user_id"),
                )
                text += f"{i}. {player_link} - {amount_due} ₽\n"
        text += f"\n🏦 Касса: <b>{fund_balance} ₽</b>"
        text += f"\n💸 Ожидаемая сумма к оплате: <b>{total_due} ₽</b>"
        payment_lines = [
            line
            for line in (
                escape_html(PAYMENT_NAME),
                escape_html(PAYMENT_BANK),
                escape_html(PAYMENT_PHONE),
            )
            if line
        ]
        if payment_lines:
            text += "\n\n<b>Реквизиты для перевода:</b>\n"
            text += "\n".join(payment_lines)
        return text

    @staticmethod
    def _format_admin_subscription_report(
        month: str,
        summary_text: str,
        charged_subscribers: list[dict[str, Any]],
        fund_balance: int,
        result: SubscriptionResult | None = None,
    ) -> str:
        """Форматирует подробный отчёт для администратора."""
        total_due = sum(
            max(int(sub["amount"]) - int(sub["old_balance"]), 0)
            for sub in charged_subscribers
        )
        text = (
            "📊 <b>Отчёт по абонементам</b>\n\n"
            f"📅 Месяц: {month}\n\n"
            f"<b>Расчёт:</b>\n{summary_text}\n\n"
        )
        text += f"<b>К оплате ({len(charged_subscribers)}):</b>\n"
        for i, sub in enumerate(charged_subscribers, 1):
            halls_str = ", ".join(sub["halls"])
            amount_due = max(int(sub["amount"]) - int(sub["old_balance"]), 0)
            text += (
                f"{i}. {escape_html(sub['name'])} — к оплате {amount_due} ₽ "
                f"(списание: {sub['amount']} ₽, было: {sub['old_balance']} ₽, "
                f"станет: {sub['new_balance']} ₽, {escape_html(halls_str)})\n"
            )
        text += f"\n🏦 Касса: <b>{fund_balance} ₽</b>"
        text += f"\n💸 Ожидаемая сумма к оплате: <b>{total_due} ₽</b>"
        return text

    async def _process_payment_deduction(
        self,
        bot: Bot,
        poll_name: str,
        roster: PollRoster,
    ) -> list[dict[str, Any]]:
        """
        Обработка списания средств с игроков без подписки для платных залов.

        Args:
            bot: Экземпляр бота
            poll_name: Название опроса
            roster: Единый состав игроков regular-опроса
        """
        # Получаем информацию о стоимости опроса из БД
        poll_templates = get_poll_templates(self._db)
        poll_config = next((p for p in poll_templates if p["name"] == poll_name), None)

        if poll_config is None:
            logging.warning(
                f"⚠️ Конфигурация опроса '{poll_name}' не найдена, списание пропущено"
            )
            return []

        cost = poll_config["cost"]
        if cost == 0:
            logging.info(
                f"ℹ️ Опрос '{poll_name}' бесплатный (cost={cost}), списание не требуется"
            )
            return [
                {
                    "player_id": entry.player_id,
                    "name": entry.rendered_name,
                    "is_subscriber": entry.is_subscriber,
                    "is_guest": entry.is_guest,
                    "guest_free_reason": "none",
                    "charged_amount": 0,
                    "charge_source": "none",
                    "balance_before": None,
                    "balance_after": None,
                }
                for entry in roster.entries
            ]

        logging.info(
            f"💳 Начало списания для опроса '{poll_name}' (стоимость: {cost}₽)"
        )

        # Список для статистики
        charged_players: list[dict[str, Any]] = []
        subscribed_players: list[str] = []
        participant_finance_rows: list[dict[str, Any]] = []
        booked_count = 0

        def append_participant_finance_row(
            entry: Any,
            *,
            is_subscriber: bool,
            is_guest: bool | None = None,
            guest_free_reason: str = "none",
            charged_amount: int = 0,
            charge_source: str = "none",
            balance_before: int | None = None,
            balance_after: int | None = None,
        ) -> None:
            participant_finance_rows.append(
                {
                    "player_id": entry.player_id,
                    "name": entry.rendered_name,
                    "is_subscriber": is_subscriber,
                    "is_guest": entry.is_guest if is_guest is None else is_guest,
                    "guest_free_reason": guest_free_reason,
                    "charged_amount": charged_amount,
                    "charge_source": charge_source,
                    "balance_before": balance_before,
                    "balance_after": balance_after,
                }
            )

        for entry in roster.entries:
            if entry.roster_bucket == "booked":
                booked_count += 1
                append_participant_finance_row(entry, is_subscriber=entry.is_subscriber)
                logging.info(
                    "  ⏭️  Игрок %s (ID: %s) в листе ожидания, списание пропущено",
                    entry.rendered_name,
                    entry.player_id,
                )
                continue

            # Проверяем, есть ли у игрока подписка
            if entry.is_subscriber:
                subscribed_players.append(entry.rendered_name)
                append_participant_finance_row(
                    entry,
                    is_subscriber=True,
                    charge_source="subscription",
                )
                logging.debug(
                    f"  ⏭️  Игрок {entry.rendered_name} (ID: {entry.player_id}) с подпиской, списание пропущено"
                )
                continue

            if entry.is_guest:
                previous_games = count_player_regular_participations(
                    self._db, entry.player_id
                )
                guest_free_reason = "none"
                if previous_games < GUEST_FREE_FIRST_GAMES:
                    guest_free_reason = "first_games"
                elif (
                    entry.roster_bucket == "main"
                    and 1 <= int(entry.sort_order) <= MIN_PLAYERS
                ):
                    guest_free_reason = "fill_min_players"

                if guest_free_reason != "none":
                    append_participant_finance_row(
                        entry,
                        is_subscriber=False,
                        is_guest=True,
                        guest_free_reason=guest_free_reason,
                    )
                    logging.info(
                        "  ⏭️  Гость %s (ID: %s) играет бесплатно, причина: %s",
                        entry.rendered_name,
                        entry.player_id,
                        guest_free_reason,
                    )
                    continue

            # Убеждаемся, что игрок есть в БД
            ensure_player(self._db, entry.player_id, entry.rendered_name)

            # Получаем текущий баланс (get_player_balance возвращает dict с ключом "balance" или None)
            player_data = get_player_balance(self._db, entry.player_id)
            old_balance = player_data.get("balance", 0) if player_data else 0

            # Списываем средства
            update_player_balance(self._db, entry.player_id, -cost)
            new_balance = old_balance - cost

            # Добавляем транзакцию в историю
            game_date = datetime.now().strftime("%d.%m.%Y")
            description = f"Зал: {poll_name} ({game_date})"
            add_transaction(
                self._db,
                entry.player_id,
                -cost,
                description,
                poll_template_id=poll_config["id"],
                poll_name_snapshot=poll_name,
            )

            charged_players.append(
                {
                    "name": entry.rendered_name,
                    "id": entry.player_id,
                    "old_balance": old_balance,
                    "new_balance": new_balance,
                }
            )
            append_participant_finance_row(
                entry,
                is_subscriber=False,
                guest_free_reason="none",
                charged_amount=cost,
                charge_source="single_game",
                balance_before=old_balance,
                balance_after=new_balance,
            )

            logging.info(
                f"  💳 Списано {cost}₽ с {entry.rendered_name} (ID: {entry.player_id}), "
                f"баланс: {old_balance}₽ → {new_balance}₽"
            )

        # Отправляем сводку админу
        if charged_players or subscribed_players:
            await self._send_admin_report(
                bot, poll_name, cost, charged_players, subscribed_players
            )

        total_charged = len(charged_players) * cost
        logging.info(
            f"✅ Списание завершено: {len(charged_players)} игроков, "
            f"итого {total_charged}₽. С подпиской: {len(subscribed_players)}. "
            f"В листе ожидания (без списания): {booked_count}"
        )
        return participant_finance_rows

    async def _send_admin_report(
        self,
        bot: Bot,
        poll_name: str,
        cost: int,
        charged_players: list[dict[str, Any]],
        subscribed_players: list[str],
    ) -> None:
        """
        Отправить сводку о списании админу.

        Args:
            bot: Экземпляр бота
            poll_name: Название опроса
            cost: Стоимость одной игры
            charged_players: Список игроков, с которых списано
            subscribed_players: Список игроков с подпиской
        """
        game_date = datetime.now().strftime("%d.%m.%Y")
        report = "💳 <b>Списание за игру</b>\n\n"
        report += f"📅 {poll_name} ({game_date})\n"
        report += f"💰 Стоимость: {cost}₽\n\n"

        if charged_players:
            report += f"<b>Списано по {cost}₽ с {len(charged_players)} игроков:</b>\n"
            for i, player in enumerate(charged_players, 1):
                balance_emoji = "🔴" if player["new_balance"] < 0 else "🟢"
                report += (
                    f"{i}. {escape_html(player['name'])} "
                    f"{balance_emoji} (баланс: {player['new_balance']}₽)\n"
                )

            total_charged = len(charged_players) * cost
            report += f"\n<b>Итого списано:</b> {total_charged}₽\n"

        if subscribed_players:
            report += f"\n<b>С подпиской (не списано): {len(subscribed_players)}</b>\n"
            for i, name in enumerate(subscribed_players, 1):
                report += f"{i}. {escape_html(name)}\n"

        # Отправляем сообщение админу
        if not ADMIN_USER_ID:
            logging.warning(
                "⚠️ ADMIN_USER_ID не задан в .env, сводка о списании не отправлена"
            )
            return

        try:
            logging.debug(f"Отправка сводки о списании админу (ID: {ADMIN_USER_ID})...")

            if ADMIN_USER_ID is not None:
                await self._safe_send_message(
                    bot,
                    chat_id=ADMIN_USER_ID,
                    text=report,
                    parse_mode="HTML",
                    action_name="send charge report to admin",
                )
            logging.info("✅ Сводка о списании отправлена админу")
        except (TimeoutError, TelegramAPIError, TelegramNetworkError, OSError):
            logging.exception(
                f"❌ Не удалось отправить сводку о списании админу (ID: {ADMIN_USER_ID})"
            )
