from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict

from returns.result import Result

# --- Generic Types

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]

@dataclass(frozen=True, slots=True)
class InvalidData:
    field: str
    detail: str


# ── DB Types ────────────────────────────────────────────

class TransactionMode(StrEnum):
    DEFERRED = "DEFERRED"
    IMMEDIATE = "IMMEDIATE"

class ConstraintKind(StrEnum):
    UNIQUE = "unique"
    NOT_NULL = "not null"
    CHECK = "check"
    DATATYPE = "datatype"
    PRIMARY_KEY = "primary key"
    FOREIGN_KEY = "foreign key"


@dataclass(frozen=True, slots=True)
class NotFound:
    entity: str
    key: object


@dataclass(frozen=True, slots=True)
class AlreadyExists:
    entity: str
    key: object


@dataclass(frozen=True, slots=True)
class ConstraintViolation:
    kind: ConstraintKind
    operation: str
    detail: str


@dataclass(frozen=True, slots=True)
class InvariantViolation:
    detail: str


@dataclass(frozen=True, slots=True)
class StorageFailure:
    operation: str
    sqlite_code: int | None
    sqlite_name: str | None
    detail: str


type DBError = (
    NotFound
    | InvalidData
    | AlreadyExists
    | ConstraintViolation
    | InvariantViolation
    | StorageFailure
)

type DBResult[T] = Result[T, DBError]


# --- Player Types ---

type PlayerId = int


class Player(TypedDict):
    id: PlayerId
    name: str | None
    fullname: str | None
    ball_donate: bool
    is_guest: bool
    balance: int

class PlayerStats(TypedDict):
    games_total: int
    main_count: int
    reserve_count: int
    booked_count: int
    subscription_games: int
    single_game_count: int
    single_game_sum: int
    balance: int


# --- Game Types ---

class GamePollStats(TypedDict):
    games_count: int
    unique_players: int
    avg_main: float
    avg_interest: float
    subscription_uses: int
    single_game_sum: int
    last_game: str | None
    poll_name_snapshot: str

class GamePollStatsSummary(TypedDict):
    games_count: int
    unique_players: int
    avg_main: float
    avg_interest: float
    subscription_uses: int
    single_game_charges: int
    single_game_sum: int
    topups_sum: int
    hall_payments_sum: int
    fund_balance: int
    monthly_polls: int


class GameInfo(TypedDict):
    poll_id: str
    kind: str
    status: str
    poll_template_id: int | None
    poll_name_snapshot: str
    question_snapshot: str
    chat_id: int
    poll_message_id: int
    info_message_id: int | None
    final_message_id: int | None
    opened_at: str
    closed_at: str | None
    game_date: str | None
    place_snapshot: str | None
    cost_snapshot: int
    cost_per_game_snapshot: int
    options_json: str
    option_poll_names_json: str
    last_info_text: str
    created_at: str
    updated_at: str
    target_month_snapshot: str | None


class ScheduledGame(GameInfo):
    """Игра на выбранную дату со временем из расписания, если зал ещё существует."""

    game_hour_utc: int | None
    game_minute_utc: int | None


# --- Poll Types ---

type PollTemplateId = int
type SubscribersByTemplateId = dict[PollTemplateId, list[PlayerId]]
type CachedPoll = dict[str, object]
type PollState = dict[str, CachedPoll]

# В модели сохранённого опроса индекс проверяет Pydantic (StrictInt),
# а в расчётах и после проверки JSON достаточно обычного int.
type MonthlyVotes[OptionIndex: int = int] = dict[PlayerId, list[OptionIndex]]
type VotersByHallName = dict[str, set[PlayerId]]
type HallNamesByPlayer = dict[PlayerId, list[str]]

# Дата по Москве в формате YYYY-MM-DD; None отменяет игры во всех залах.
type GameSkip = tuple[str, PollTemplateId | None]
type GameSkips = list[GameSkip]


class PollTemplate(TypedDict):
    """Сохранённый шаблон со всеми полями и списком подписчиков."""

    id: PollTemplateId  # Стабильный идентификатор шаблона
    name: str  # Уникальное отображаемое имя
    place: str | None
    message: str  # Текст сообщения
    open_day: str  # День открытия опроса (mon, tue, wed, ...)
    open_hour_utc: int  # Час открытия (UTC)
    open_minute_utc: int  # Минута открытия (UTC)
    game_day: str  # День игры
    game_hour_utc: int  # Час игры (UTC)
    game_minute_utc: int  # Минута игры (UTC)
    cost: int
    cost_per_game: int
    enabled: int
    created_at: str
    updated_at: str
    subs: list[PlayerId]


class PollTemplateInput(TypedDict):
    """Данные для создания или изменения шаблона опроса."""

    name: str
    message: str
    id: NotRequired[PollTemplateId]
    place: NotRequired[str | None]
    open_day: NotRequired[str]
    open_hour_utc: NotRequired[int]
    open_minute_utc: NotRequired[int]
    game_day: NotRequired[str]
    game_hour_utc: NotRequired[int]
    game_minute_utc: NotRequired[int]
    cost: NotRequired[int]
    cost_per_game: NotRequired[int]
    enabled: NotRequired[int]
    subs: NotRequired[list[PlayerId]]


class CompletedHallForm(TypedDict):
    """Данные мастера после проверки всех шагов, время ещё московское."""

    name: str
    place: str | None
    message: str
    game_day_msk: str
    game_time_msk: str
    open_day_msk: str
    open_time_msk: str
    cost: int
    cost_per_game: int
    enabled: int
    id: NotRequired[PollTemplateId]
    subs: NotRequired[list[PlayerId]]


type ChargeSource = Literal["single_game", "subscription", "none"]
type RosterBucket = Literal["main", "reserve", "booked"]
type GuestFreeReason = Literal["first_games", "fill_min_players", "none"]


class GameParticipant(TypedDict):
    """Финансовый итог участия игрока в закрытой игре."""

    player_id: int
    roster_bucket: RosterBucket
    sort_order: int
    is_subscriber: NotRequired[bool]
    is_guest: NotRequired[bool]
    guest_free_reason: NotRequired[GuestFreeReason]
    charged_amount: NotRequired[int]
    charge_source: NotRequired[ChargeSource]
    balance_before: NotRequired[int | None]
    balance_after: NotRequired[int | None]


class SingleGameCharge(TypedDict):
    id: PlayerId
    name: str
    old_balance: int
    new_balance: int


class SingleGameIncomeRow(TypedDict):
    games_count: int
    single_game_charges: int
    single_game_sum: int
    avg_income_per_game: float


SingleGameIncomeStats = TypedDict(
    "SingleGameIncomeStats",
    {
        "global": SingleGameIncomeRow,
        "by_poll_template_id": dict[int, SingleGameIncomeRow],
    },
)


@dataclass(frozen=True)
class PollOpenResult:
    """При миграции меняется chat_id, но подтверждения открытия ещё нет."""

    chat_id: int
    poll_id: str | None = None


@dataclass(frozen=True)
class PollCreationSpec:
    """Готовый payload и снапшоты для создания опроса."""

    kind: str
    poll_name: str
    question: str
    options: tuple[str, ...] = ()
    allows_multiple_answers: bool = False
    subs: tuple[int, ...] = ()
    option_poll_names: tuple[str | None, ...] = ()
    poll_template_id: int | None = None
    place_snapshot: str = ""
    cost_snapshot: int = 0
    cost_per_game_snapshot: int = 0
    target_month_snapshot: str | None = None
    game_date: str | None = None  # Дата игры в Москве (YYYY-MM-DD)


class ParticipantCharge(TypedDict):
    """Фактическое списание и статус участника на момент закрытия игры."""

    player_id: PlayerId
    charged_amount: int
    charge_source: ChargeSource
    is_subscriber: bool


class SubscriptionDebit(TypedDict):
    """Исходная покупка абонемента и возвраты по ней за конкретный зал."""

    id: int
    player_id: PlayerId
    paid: int
    description: str
    subscription_json: str | None
    previous_games: int
    returned: int


type CancellationCharges = tuple[list[ParticipantCharge], list[SubscriptionDebit]]


@dataclass(frozen=True)
class GameRefund:
    poll_id: str
    player_id: int
    amount: int
    subscription_id: int | None = None  # Транзакция исходного списания за абонемент
    previously_returned: int = 0


# ── Результаты расчёта абонемента ────────────────────────────────────────────


@dataclass
class HallBreakdown:
    """Расчёт стоимости одного зала."""

    poll_template_id: int
    name: str
    cost_per_game: int
    games_in_month: int
    monthly_rent: int
    num_subs: int
    per_person: int  # Единая цена абонемента за 1 зал, 0 если нет подписчиков
    skipped_dates: tuple[str, ...] = ()


@dataclass
class SubscriberCharge:
    """Итоговая сумма списания с одного подписчика."""

    user_id: int
    total: int  # Суммарная стоимость по всем залам
    halls: list[str] = field(default_factory=list)  # Названия залов


@dataclass
class SubscriptionResult:
    """Полный результат расчёта абонемента."""

    paid_polls: list[HallBreakdown]
    subscriber_charges: list[SubscriberCharge]
    price_per_hall: int = 0          # Единая цена абонемента за 1 зал
    combo_price: int = 0             # Комбо-цена за 2 зала, со скидкой
    expected_singles_income: int = 0  # Прогнозируемый доход с разовых игроков
    projected_savings: int = 0       # Прогноз казны на конец месяца
    # Цена абонемента по количеству выбранных залов: hall_count -> price.
    tier_prices: dict[int, int] = field(default_factory=dict)
