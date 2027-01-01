"""Объект управления базой данных"""

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import wraps
from pathlib import Path
from stat import S_ISREG
from typing import Concatenate, Literal

from returns.result import Failure, Success, safe

from .db_fund import (
    FUND_BALANCE_KEY,
    FundBalanceError,
    change_fund_balance,
    read_fund_balance,
)
from .db_schema import SCHEMA_VERSION as SCHEMA_VERSION
from .db_schema import new_database_file, open_existing
from .db_votes import read_monthly_votes, valid_option_ids
from .types import (
    AlreadyExists,
    CancellationCharges,
    ConstraintKind,
    ConstraintViolation,
    DBError,
    DBResult,
    GameInfo,
    GameParticipant,
    GamePollStats,
    GamePollStatsSummary,
    GameRefund,
    GameSkip,
    GameSkips,
    InvalidData,
    InvariantViolation,
    JsonValue,
    MonthlyVotes,
    NotFound,
    ParticipantCharge,
    Player,
    PlayerId,
    PlayerStats,
    PollState,
    PollTemplate,
    PollTemplateId,
    PollTemplateInput,
    ScheduledGame,
    SingleGameIncomeRow,
    SingleGameIncomeStats,
    StorageFailure,
    SubscribersByTemplateId,
    SubscriptionDebit,
    TransactionMode,
)
from .utils import next_game_moscow, normalize_telegram_username

LOGGER = logging.getLogger(__name__)

# Ключи хранения в kv_store
BOT_STATE_KEY = "bot_state"
POLL_STATE_KEY = "poll_state"
BACKUP_RETENTION_DAYS = 10


class DB:
    """Соединение с уже подготовленной БД. Конструктор не меняет схему."""

    def __init__(
        self,
        path: str | Path,
        logger: logging.Logger | None = None,
    ):
        self.logger: logging.Logger = logger or LOGGER
        self.path = Path(path).resolve()
        self.logger.debug("Открытие БД: %s", self.path)

        self.conn = open_existing(self.path, startup=True)
        try:
            self.conn.autocommit = True
            self.conn.row_factory = sqlite3.Row
        except BaseException:
            self.conn.close()
            raise

    def close(self) -> None:
        self.conn.close()


class _InvalidField(sqlite3.DataError):
    """Ошибка формата на границе SQLite, а не произвольный ValueError из кода."""

    def __init__(self, field: str, detail: str):
        super().__init__(detail)
        self.error = InvalidData(field, detail)


def _integer(value: object, field: str) -> int:
    # Приведение через int() на границе SQLite молча обрезало бы дробную сумму.
    if type(value) is not int:
        raise _InvalidField(field, "Ожидалось целое число")
    return value


def _poll_id(value: object) -> str:
    # TEXT affinity в SQLite иначе приравняет числовой аргумент к строковому ID.
    if not isinstance(value, str):
        raise _InvalidField("poll_id", "Ожидался строковый идентификатор опроса")
    return value


# Python 3.15 не экспортирует расширенный код SQLite для таблиц STRICT.
_SQLITE_CONSTRAINT_DATATYPE = 3091

_CONSTRAINT_KINDS = {
    _SQLITE_CONSTRAINT_DATATYPE: ConstraintKind.DATATYPE,
    sqlite3.SQLITE_CONSTRAINT_UNIQUE: ConstraintKind.UNIQUE,
    sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY: ConstraintKind.PRIMARY_KEY,
    sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY: ConstraintKind.FOREIGN_KEY,
    sqlite3.SQLITE_CONSTRAINT_CHECK: ConstraintKind.CHECK,
    sqlite3.SQLITE_CONSTRAINT_NOTNULL: ConstraintKind.NOT_NULL,
}


def map_sqlite_error(error: sqlite3.Error, *, operation: str) -> DBError:
    """Преобразует ошибку SQLite в соответствующий объект DBError."""
    match error:
        case _InvalidField(error=invalid):
            return invalid
        case FundBalanceError():
            return InvariantViolation(str(error))
        case sqlite3.IntegrityError(sqlite_errorcode=code) if code in _CONSTRAINT_KINDS:
            return ConstraintViolation(_CONSTRAINT_KINDS[code], operation, str(error))
        case _:
            # У исключений, созданных не самим SQLite, кода и имени может не быть.
            return StorageFailure(
                operation=operation,
                sqlite_code=getattr(error, "sqlite_errorcode", None),
                sqlite_name=getattr(error, "sqlite_errorname", None),
                detail=str(error),
            )


type _DBOperation[T, **P] = Callable[Concatenate[DB, P], DBResult[T]]


def query[T, **P](operation: _DBOperation[T, P]) -> _DBOperation[T, P]:
    """Один SELECT не требует отдельной транзакции и не завершает чужую."""

    @wraps(operation)
    def wrapper(db: DB, *args: P.args, **kwargs: P.kwargs) -> DBResult[T]:
        try:
            return operation(db, *args, **kwargs)
        except sqlite3.Error as error:
            return Failure(map_sqlite_error(error, operation=operation.__name__))

    return wrapper


def _rollback_best_effort(conn: sqlite3.Connection, *, operation_name: str) -> None:
    try:
        # SQLite мог уже откатить запись сам. Даже проверка состояния может
        # завершиться ошибкой, если соединение закрылось во время операции.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        LOGGER.exception("Не удалось откатить транзакцию %s", operation_name)


@contextmanager
def transaction(
    db: DB,
    *,
    operation_name: str,
    mode: TransactionMode = TransactionMode.IMMEDIATE,
) -> Generator[sqlite3.Connection]:
    """Граница синхронной транзакции на соединении бота."""
    conn = db.conn
    # Отказ BEGIN, в том числе при вложенной записи, не даёт права на откат.
    conn.execute(f"BEGIN {mode.value}")
    try:
        yield conn
        # Доменный отказ мог уже завершить транзакцию явным ROLLBACK.
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        _rollback_best_effort(conn, operation_name=operation_name)
        raise


def run_transaction[T](
    db: DB,
    *,
    operation_name: str,
    operation: Callable[[], DBResult[T]],
    mode: TransactionMode = TransactionMode.IMMEDIATE,
) -> DBResult[T]:
    """Только владелец успешного BEGIN вправе завершить транзакцию."""
    conn = db.conn
    try:
        if conn.in_transaction:
            return Failure(
                InvariantViolation(
                    f"Операция {operation_name} пытается начать "
                    "вложенную транзакцию без SAVEPOINT"
                )
            )

        with transaction(db, operation_name=operation_name, mode=mode):
            result = operation()
            match result:
                case Success(_):
                    return result
                case Failure(_):
                    conn.execute("ROLLBACK")
                    return result
                case _:
                    raise TypeError(
                        f"{operation_name} вернула не Result: {type(result).__name__}"
                    )
    except sqlite3.Error as error:
        return Failure(map_sqlite_error(error, operation=operation_name))


def read_snapshot[T, **P](operation: _DBOperation[T, P]) -> _DBOperation[T, P]:
    """Несколько SELECT на одном снимке без резервирования права записи."""

    @query
    @wraps(operation)
    def wrapper(db: DB, *args: P.args, **kwargs: P.kwargs) -> DBResult[T]:
        # Внешняя операция уже обеспечивает согласованность. В этом случае
        # даже при ошибке чтения решение об откате остаётся за ней.
        if db.conn.in_transaction:
            return operation(db, *args, **kwargs)
        return run_transaction(
            db,
            operation_name=operation.__name__,
            operation=lambda: operation(db, *args, **kwargs),
            mode=TransactionMode.DEFERRED,
        )

    return wrapper


def transactional[T, **P](operation: _DBOperation[T, P]) -> _DBOperation[T, P]:
    """Запись резервирует право изменения БД до первого чтения."""

    @wraps(operation)
    def wrapper(db: DB, *args: P.args, **kwargs: P.kwargs) -> DBResult[T]:
        return run_transaction(
            db,
            operation_name=operation.__name__,
            operation=lambda: operation(db, *args, **kwargs),
        )

    return wrapper


def _backup_dir(db_path: Path) -> Path:
    return db_path.parent / "backups"


def _backup_label(reason: str) -> str:
    label = "".join(
        char if char.isalnum() or char in "-_" else "_"
        for char in reason.strip().lower()
    )
    return label.strip("_") or "manual"


def create_backup(db: DB, reason: str) -> DBResult[Path]:
    """Снимает копию в потоке владельца соединения, включая записи из WAL."""
    try:
        # backup() ждал бы завершения собственной записи, блокируя event loop.
        if db.conn.in_transaction:
            return Failure(
                InvariantViolation("Нельзя создавать бэкап внутри транзакции")
            )
        # Открытое соединение может пережить исчезновение файла или тома.
        # Не создаём каталог копий на месте пропавшего тома.
        db.path.stat()
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        path = _backup_dir(db.path) / f"{stamp}_{_backup_label(reason)}.sqlite3"
        with (
            new_database_file(path) as stage,
            closing(sqlite3.connect(stage)) as target,
        ):
            db.conn.backup(target)
        return Success(path)
    except sqlite3.Error as error:
        return Failure(map_sqlite_error(error, operation="create_backup"))
    except OSError as error:
        return Failure(StorageFailure("create_backup", None, None, str(error)))


def cleanup_old_backups(
    db_path: Path,
    retention_days: int = BACKUP_RETENTION_DAYS,
    now: datetime | None = None,
) -> DBResult[int]:
    """Удаляет старые снимки по пути, не обращаясь к соединению бота."""
    if type(retention_days) is not int or retention_days < 0:
        return Failure(
            InvalidData("retention_days", "Ожидалось целое число дней от нуля")
        )
    current_time = now if now is not None else datetime.now(UTC)
    if current_time.utcoffset() is None:
        return Failure(InvalidData("now", "Нужно время с часовым поясом"))
    cutoff = (current_time - timedelta(days=retention_days)).timestamp()
    deleted = 0
    try:
        # glob подавляет ошибки обхода. Только отсутствие самого каталога
        # означает, что ещё не было копий, а не отказ хранилища.
        try:
            files = list(_backup_dir(db_path).iterdir())
        except FileNotFoundError:
            return Success(0)
        for path in files:
            if path.suffix != ".sqlite3":
                continue
            info = path.lstat()
            if S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                path.unlink()
                deleted += 1
    except OSError as error:
        return Failure(StorageFailure("cleanup_old_backups", None, None, str(error)))
    return Success(deleted)


@safe(exceptions=(TypeError, ValueError))
def serialize_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)

@safe(exceptions=(TypeError, ValueError))
def deserialize_json(value: str) -> JsonValue:
    return json.loads(value)


@transactional
def save_state(db: DB, key: str, value: object) -> DBResult[None]:
    return _save_state(db, key, value)


def _save_state(db: DB, key: str, value: object) -> DBResult[None]:
    if key == FUND_BALANCE_KEY:
        return Failure(
            InvariantViolation("Нельзя перезаписать fund_balance через save_state")
        )

    def persist(payload: str) -> None:
        db.logger.debug(
            f"Сохранение состояния: ключ='{key}', "
            f"размер данных={len(payload)} байт"
        )
        db.conn.execute(
            """
                INSERT INTO kv_store(key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(KEY) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
            """,
            (key, payload),
        )
        db.logger.debug(f"✅ Состояние '{key}' успешно сохранено")

    return serialize_json(value).alt(
        lambda error: InvalidData(field=key, detail=str(error))
    ).map(persist)


@query
def load_state(
    db: DB,
    key: str,
    default: object = None,
) -> DBResult[object]:
    """Загружает состояние по ключу, возвращает default при отсутствии."""
    if key == FUND_BALANCE_KEY:
        return Success(read_fund_balance(db.conn))
    row = db.conn.execute(
        "SELECT value FROM kv_store WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return Success(default)

    return deserialize_json(str(row[0])).alt(
        lambda error: InvalidData(
            field=key,
            detail=str(error),
        )
    )


# --- PLAYER ---

def _player_from_row(row: sqlite3.Row) -> Player:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "fullname": row["fullname"],
        "ball_donate": bool(row["ball_donate"]),
        "is_guest": bool(row["is_guest"]),
        "balance": _integer(row["balance"], "players.balance"),
    }

@transactional
def insert_player(db: DB, player_id: int) -> DBResult[None]:
    db.conn.execute(
        "INSERT INTO players (id, name, fullname) VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
        (player_id, f"user{player_id}", f"User {player_id}"),
    )
    return Success(None)

@query
def get_all_players(db: DB) -> DBResult[list[Player]]:
    cursor = db.conn.execute(
        "SELECT id, name, fullname, ball_donate, is_guest, balance FROM players"
    )
    return Success([_player_from_row(row) for row in cursor.fetchall()])


@query
def get_players_with_balance(db: DB) -> DBResult[list[Player]]:
    cursor = db.conn.execute(
        "SELECT id, name, fullname, ball_donate, is_guest, balance FROM players "
        "WHERE balance != 0 ORDER BY fullname ASC"
    )
    return Success([_player_from_row(row) for row in cursor.fetchall()])


def _get_player_balance(db: DB, user_id: int) -> DBResult[int]:
    """Возвращает баланс конкретного игрока."""
    row = db.conn.execute(
        "SELECT balance FROM players WHERE id = ?",
        (user_id,),
    ).fetchone()

    if row:
        return Success(_integer(row["balance"], "players.balance"))
    return Failure(NotFound(entity="player", key=user_id))

@query
def get_player_balance(db: DB, user_id: int) -> DBResult[int]:
    """Возвращает баланс конкретного игрока."""
    return _get_player_balance(db, user_id)


@query
def get_player_info(db: DB, user_id: int) -> DBResult[Player]:
    row = db.conn.execute(
        "SELECT id, name, fullname, ball_donate, is_guest, balance FROM players WHERE id = ?",
        (user_id,),
    ).fetchone()
    if row is None:
        return Failure(NotFound(entity="player", key=user_id))
    return Success(_player_from_row(row))


def _update_player_balance(db: DB, player_id: int, amount: int) -> DBResult[None]:
    cursor = db.conn.execute(
        "UPDATE players SET balance = balance + ? WHERE id = ?",
        (amount, player_id),
    )
    if cursor.rowcount == 0:
        return Failure(NotFound("player", player_id))
    return Success(None)

@transactional
def update_player_balance(db: DB, player_id: int, amount: int) -> DBResult[None]:
    return _update_player_balance(db, player_id, amount)


@transactional
def rename_player(db: DB, user_id: PlayerId, fullname: str) -> DBResult[None]:
    fullname = fullname.strip()
    if not fullname:
        return Failure(InvalidData("fullname", "Имя игрока не может быть пустым"))

    cursor = db.conn.execute(
        "UPDATE players SET fullname = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (fullname, user_id),
    )
    if cursor.rowcount == 0:
        return Failure(NotFound("player", user_id))
    return Success(None)


@transactional
def toggle_player_ball_donate(db: DB, user_id: int) -> DBResult[bool]:
    row = db.conn.execute(
        "UPDATE players SET ball_donate = 1 - ball_donate WHERE id = ? RETURNING ball_donate",
        (user_id,),
    ).fetchone()
    if row is None:
        return Failure(NotFound("player", user_id))
    return Success(bool(row[0]))


@transactional
def set_player_guest(db: DB, user_id: int, is_guest: bool) -> DBResult[None]:
    cursor = db.conn.execute(
        """
        UPDATE players
        SET is_guest = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (1 if is_guest else 0, user_id),
    )
    if cursor.rowcount > 0:
        return Success(None)
    return Failure(NotFound(entity="player", key=user_id))

@query
def get_guest_players(db: DB) -> DBResult[list[Player]]:
    cursor = db.conn.execute(
        """
        SELECT id, name, fullname, ball_donate, is_guest, balance
        FROM players
        WHERE is_guest = 1
        ORDER BY COALESCE(fullname, name, id)
        """
    )
    return Success([_player_from_row(row) for row in cursor.fetchall()])


@query
def find_player_by_name(db: DB, query: str) -> DBResult[list[Player]]:
    """Ищет игроков по части имени или fullname."""
    pattern = f"%{query}%"
    cursor = db.conn.execute(
        "SELECT id, name, fullname, ball_donate, is_guest, balance "
        "FROM players WHERE name LIKE ? OR fullname LIKE ? ORDER BY fullname ASC",
        (pattern, pattern),
    )
    return Success([_player_from_row(row) for row in cursor.fetchall()])


@transactional
def ensure_player(db: DB, user_id: int, name: str | None = None, fullname: str | None = None) \
    -> DBResult[None]:
    """
    Гарантирует наличие игрока в базе данных.

    При конфликте (игрок уже существует):
    - name обновляется свежим Telegram username, если он валидный и не пустой
    - fullname обновляется только если поле в БД пустое (NULL)

    Это сохраняет вручную установленные отображаемые имена, но не держит
    устаревшие Telegram username.
    """
    name = normalize_telegram_username(name)
    db.conn.execute(
        """
        INSERT INTO players (id, name, fullname)
        VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = COALESCE(excluded.name, players.name),
            fullname = COALESCE(players.fullname, excluded.fullname),
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, name, fullname),
    )
    return Success(None)


def makePollTemplate(row: sqlite3.Row, subs: list[PlayerId]) -> PollTemplate:
    """Преобразует строку poll_templates в тип приложения."""
    return {
        "id": row["id"],
        "name": row["name"],
        "place": row["place"],
        "message": row["message"],
        "open_day": row["open_day"],
        "open_hour_utc": _integer(row["open_hour_utc"], "poll_templates.open_hour_utc"),
        "open_minute_utc": _integer(row["open_minute_utc"], "poll_templates.open_minute_utc"),
        "game_day": row["game_day"],
        "game_hour_utc": _integer(row["game_hour_utc"], "poll_templates.game_hour_utc"),
        "game_minute_utc": _integer(row["game_minute_utc"], "poll_templates.game_minute_utc"),
        "cost": _integer(row["cost"], "poll_templates.cost"),
        "cost_per_game": _integer(row["cost_per_game"], "poll_templates.cost_per_game"),
        "enabled": _integer(row["enabled"], "poll_templates.enabled"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "subs": subs,
    }


def _templates_with_subscribers(db: DB, rows: list[sqlite3.Row]) -> list[PollTemplate]:
    subs: SubscribersByTemplateId = defaultdict(list)
    for template_id, player_id in db.conn.execute(
        "SELECT poll_template_id, user_id FROM poll_subscriptions"
    ):
        subs[template_id].append(player_id)
    return [makePollTemplate(row, subs[row["id"]]) for row in rows]


@read_snapshot
def get_poll_templates(db: DB) -> DBResult[list[PollTemplate]]:
    """Возвращает все шаблоны опросов из БД."""
    rows = db.conn.execute("SELECT * FROM poll_templates ORDER BY id").fetchall()
    return Success(_templates_with_subscribers(db, rows))


_INSERT_SUBSCRIPTION = """
    INSERT INTO poll_subscriptions (poll_template_id, user_id) VALUES (?, ?)
    ON CONFLICT(poll_template_id, user_id) DO NOTHING
"""


@transactional
def add_poll_subscription(db: DB, poll_template_id: int, user_id: int) -> DBResult[None]:
    """Добавляет игрока в подписчики конкретного шаблона опроса."""
    try:
        cursor = db.conn.execute(_INSERT_SUBSCRIPTION, (poll_template_id, user_id))
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            raise
        # SQLite не указывает, какой из двух внешних ключей нарушен.
        # Если отсутствуют оба, сохраняем приоритет ошибки по залу.
        hall = db.conn.execute(
            "SELECT 1 FROM poll_templates WHERE id = ?", (poll_template_id,)
        ).fetchone()
        if hall is None:
            return Failure(NotFound("hall", poll_template_id))
        return Failure(NotFound("player", user_id))
    if cursor.rowcount == 0:
        return Failure(AlreadyExists("poll_subscription", (poll_template_id, user_id)))
    return Success(None)

@transactional
def save_poll_template(
    db: DB,
    template: PollTemplateInput | PollTemplate,
    *,
    match_by: Literal["name", "id"] = "name",
) -> DBResult[int]:
    """Сохраняет или обновляет шаблон опроса и его подписчиков.

    По умолчанию сохраняет старое поведение: upsert по уникальному ``name``.
    ``match_by="id"`` используется для админского редактирования и выполняет
    только UPDATE существующей строки без создания нового шаблона.
    """
    if match_by not in {"name", "id"}:
        return Failure(InvalidData("match_by", "Ожидалось 'name' или 'id'"))

    values = (
        template["name"],
        template.get("place", ""),
        template["message"],
        template.get("open_day", "*"),
        template.get("open_hour_utc", 0),
        template.get("open_minute_utc", 0),
        template.get("game_day", "*"),
        template.get("game_hour_utc", 0),
        template.get("game_minute_utc", 0),
        template.get("cost", 0),
        template.get("cost_per_game", 0),
        template.get("enabled", 1),
    )

    if match_by == "name":
        row = db.conn.execute(
            """
            INSERT INTO poll_templates (
                name, place, message, open_day, open_hour_utc, open_minute_utc,
                game_day, game_hour_utc, game_minute_utc, cost, cost_per_game, enabled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                place = excluded.place,
                message = excluded.message,
                open_day = excluded.open_day,
                open_hour_utc = excluded.open_hour_utc,
                open_minute_utc = excluded.open_minute_utc,
                game_day = excluded.game_day,
                game_hour_utc = excluded.game_hour_utc,
                game_minute_utc = excluded.game_minute_utc,
                cost = excluded.cost,
                cost_per_game = excluded.cost_per_game,
                enabled = excluded.enabled,
                updated_at = CURRENT_TIMESTAMP
            RETURNING id
            """,
            values,
        ).fetchone()
        poll_template_id = row[0]
    else:
        if "id" not in template:
            return Failure(InvalidData("id", "Для обновления нужен ID зала"))
        poll_template_id = template["id"]
        try:
            cursor = db.conn.execute(
                """
                UPDATE poll_templates
                SET
                    name = ?,
                    place = ?,
                    message = ?,
                    open_day = ?,
                    open_hour_utc = ?,
                    open_minute_utc = ?,
                    game_day = ?,
                    game_hour_utc = ?,
                    game_minute_utc = ?,
                    cost = ?,
                    cost_per_game = ?,
                    enabled = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (*values, poll_template_id),
            )
        except sqlite3.IntegrityError as error:
            # В шаблоне уникально только имя. CHECK и NOT NULL должен
            # классифицировать общий адаптер, а не обработчик переименования.
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                return Failure(AlreadyExists("hall", template["name"]))
            raise
        if cursor.rowcount == 0:
            return Failure(NotFound("hall", poll_template_id))

    if "subs" in template:
        db.conn.execute(
            "DELETE FROM poll_subscriptions WHERE poll_template_id = ?",
            (poll_template_id,),
        )
        db.conn.executemany(
            _INSERT_SUBSCRIPTION,
            ((poll_template_id, user_id) for user_id in template["subs"]),
        )
    return Success(poll_template_id)


@transactional
def clear_paid_poll_subscriptions(db: DB) -> DBResult[None]:
    db.conn.execute(
        """
        DELETE FROM poll_subscriptions
        WHERE poll_template_id IN (
            SELECT id FROM poll_templates WHERE cost > 0
        )
        """
    )
    return Success(None)


def _check_game_date(value: object, field: str = "game_date") -> None:
    # fromisoformat принимает и YYYYMMDD, но для сортировки и поиска по паре
    # одна московская дата должна иметь единственное текстовое представление.
    try:
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError as error:
        raise _InvalidField(field, f"Ожидалась дата YYYY-MM-DD, получено {value!r}") from error


def _check_game_date_and_hall(game_date: str, hall_id: PollTemplateId | None) -> None:
    _check_game_date(game_date)
    if hall_id is not None:
        _integer(hall_id, "hall_id")


def _game_skip(game_date: str, hall_id: PollTemplateId | None) -> GameSkip:
    _check_game_date_and_hall(game_date, hall_id)
    return game_date, hall_id


# Для NULL обычный составной UNIQUE не видит повторов. Общие отмены
# защищает отдельный частичный индекс на дату.
_INSERT_GAME_SKIP = """
    INSERT INTO game_skips (game_date, poll_template_id) VALUES (?, ?)
    ON CONFLICT(game_date, poll_template_id) DO NOTHING
    ON CONFLICT(game_date) WHERE poll_template_id IS NULL DO NOTHING
"""


@transactional
def add_game_skip(
    db: DB, game_date: str, hall_id: PollTemplateId | None = None
) -> DBResult[None]:
    """Исключает игру в одном зале или во всех залах на дату по Москве."""
    key = _game_skip(game_date, hall_id)
    try:
        cursor = db.conn.execute(_INSERT_GAME_SKIP, key)
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            return Failure(NotFound("hall", hall_id))
        raise
    if cursor.rowcount == 0:
        return Failure(AlreadyExists("game_skip", key))
    return Success(None)


@transactional
def remove_game_skip(
    db: DB, game_date: str, hall_id: PollTemplateId | None = None
) -> DBResult[None]:
    """Без ID зала снимает все исключения на дату, а не только общее."""
    key = _game_skip(game_date, hall_id)
    cursor = db.conn.execute(
        """
        DELETE FROM game_skips
        WHERE game_date = ?1 AND (?2 IS NULL OR poll_template_id = ?2)
        """,
        key,
    )
    if cursor.rowcount == 0:
        return Failure(NotFound("game_skip", key))
    return Success(None)


@query
def get_game_skips(db: DB) -> DBResult[GameSkips]:
    """Возвращает исключения по дате и ID зала, общее первым в каждой дате."""
    rows = db.conn.execute(
        """
        SELECT game_date, poll_template_id FROM game_skips
        ORDER BY game_date, poll_template_id
        """
    )
    return Success([_game_skip(day, hall_id) for day, hall_id in rows])


@transactional
def add_transaction(
    db: DB,
    player_id: int,
    amount: int,
    description: str,
    poll_template_id: int | None = None,
    poll_name_snapshot: str | None = None,
) -> DBResult[None]:
    """
    Добавляет транзакцию в историю.

    Args:
        player_id: ID игрока
        amount: Сумма транзакции (отрицательная для списания)
        description: Описание транзакции
        poll_template_id: ID шаблона опроса (необязательно)
        poll_name_snapshot: Историческое имя зала в момент транзакции
    """
    db.conn.execute(
        """
        INSERT INTO transactions (
            player_id, amount, description, poll_template_id, poll_name_snapshot
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (player_id, amount, description, poll_template_id, poll_name_snapshot),
    )
    db.logger.debug(
        "✅ Транзакция добавлена: "
        f"player_id={player_id}, amount={amount}, poll_template_id={poll_template_id}, "
        f"poll_name_snapshot={poll_name_snapshot}"
    )
    return Success(None)


# ── Fund (касса) ────────────────────────────────────────────────────────────

@query
def get_fund_balance(db: DB) -> DBResult[int]:
    """Возвращает текущий баланс кассы."""
    return Success(read_fund_balance(db.conn))


def _update_fund_balance(db: DB, amount: int) -> DBResult[None]:
    change_fund_balance(db.conn, amount)
    return Success(None)

@transactional
def update_fund_balance(db: DB, amount: int) -> DBResult[None]:
    """
    Атомарно изменяет баланс кассы на указанную сумму.

    Args:
        amount: Сумма изменения (положительная — пополнение, отрицательная — списание)
    """
    return _update_fund_balance(db, amount)


def _subscription_json(raw: object, field: str = "subscription_json") -> str | None:
    # Только SQL NULL означает старое списание без разбивки. Повреждённый
    # снимок нельзя заменять расчётом по названиям залов из описания.
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise _InvalidField(field, "Ожидалась строка JSON с разбивкой абонемента")

    def unique_fields(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        # Обычный json.loads оставляет последнее значение повторного ключа.
        # Так из двух разных чисел оплаченных игр мы бы молча выбрали одно.
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise _InvalidField(field, "Повтор ключа в разбивке абонемента")
        return fields

    try:
        halls: JsonValue = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as error:
        raise _InvalidField(field, "Некорректный JSON абонемента") from error
    if not isinstance(halls, dict) or not halls:
        raise _InvalidField(field, "Ожидался непустой объект с залами")
    for key, hall in halls.items():
        try:
            if str(int(key)) != key:
                raise ValueError
        except ValueError as error:
            raise _InvalidField(field, f"Некорректный ID зала: {key!r}") from error
        match hall:
            case {"games": games, "excluded": list() as excluded}:
                if type(games) is not int or games <= 0:
                    raise _InvalidField(field, f"Зал {key}: нужно положительное число игр")
                for day in excluded:
                    _check_game_date(day, field)
            case _:
                raise _InvalidField(field, f"Зал {key}: нужны games и список excluded")
    # Порядок залов определяет, на какой зал придётся остаток от деления цены комбо.
    # Сохраняем исходный текст, не пересобирая объект и не сортируя ключи.
    return raw


def _insert_transaction(
    db: DB,
    *,
    player_id: int,
    amount: int,
    description: str,
    poll_template_id: int | None = None,
    poll_name_snapshot: str | None = None,
    subscription_json: str | None = None,
) -> DBResult[None]:
    db.conn.execute(
        """
        INSERT INTO transactions (
            player_id, amount, description, poll_template_id, poll_name_snapshot, subscription_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (player_id, amount, description, poll_template_id, poll_name_snapshot, subscription_json),
    )
    return Success(None)


@transactional
def update_player_and_fund_balance_atomic(
    db: DB,
    player_id: int,
    amount: int,
    description: str,
    poll_template_id: int | None = None,
    poll_name_snapshot: str | None = None,
) -> DBResult[None]:
    """
    Атомарно изменяет баланс игрока, кассу и добавляет транзакцию в одной транзакции.

    Используется для оплаты игроков, где все три операции должны выполниться
    вместе или откатиться целиком.

    Args:
        player_id: ID игрока
        amount: Сумма изменения баланса (положительная — оплата)
        description: Описание транзакции
        poll_template_id: ID шаблона опроса (необязательно)
        poll_name_snapshot: Историческое имя зала (необязательно)

    Returns:
        Success(None) или Failure с причиной отказа всей оплаты.
    """

    return (
        _update_player_balance(db, player_id=player_id, amount=amount) \
            .bind(lambda _: _update_fund_balance(db, amount=amount)) \
            .bind(lambda _: _insert_transaction(
                db,
                player_id=player_id,
                amount=amount,
                description=description,
                poll_template_id=poll_template_id,
                poll_name_snapshot=poll_name_snapshot,
            ))
    )


@transactional
def update_player_and_transaction_atomic(
    db: DB,
    player_id: int,
    amount: int,
    description: str,
    poll_template_id: int | None = None,
    poll_name_snapshot: str | None = None,
    *,
    subscription_json: str | None = None,
) -> DBResult[None]:
    """Восстановление баланса или списание за абонемент без изменения кассы."""
    return _update_player_and_transaction(
        db,
        player_id,
        amount,
        description,
        poll_template_id,
        poll_name_snapshot,
        _subscription_json(subscription_json),
    )


def _update_player_and_transaction(
    db: DB,
    player_id: PlayerId,
    amount: int,
    description: str,
    poll_template_id: PollTemplateId | None,
    poll_name_snapshot: str | None,
    subscription_json: str | None = None,
) -> DBResult[None]:
    return _update_player_balance(db, player_id, amount).bind(
        lambda _: _insert_transaction(
            db,
            player_id=player_id,
            amount=amount,
            description=description,
            poll_template_id=poll_template_id,
            poll_name_snapshot=poll_name_snapshot,
            subscription_json=subscription_json,
        )
    )


# ── Hall payments (оплата залов) ─────────────────────────────────────────────

@read_snapshot
def get_unpaid_halls(db: DB, month: str) -> DBResult[list[PollTemplate]]:
    """
    Возвращает платные залы (cost_per_game > 0), ещё не оплаченные в данном месяце.

    Args:
        month: Месяц в формате "YYYY-MM"

    Returns:
        Список шаблонов опросов с cost_per_game > 0, не имеющих записи в hall_payments
    """
    _check_month(month)
    template_rows = db.conn.execute(
        """
        SELECT pt.*
        FROM poll_templates pt
        WHERE pt.cost_per_game > 0
            AND pt.id NOT IN (
                SELECT hp.poll_template_id FROM hall_payments hp WHERE hp.month = ?
            )
        ORDER BY pt.id
        """,
        (month,),
    ).fetchall()
    return Success(_templates_with_subscribers(db, template_rows))

# deprecated
@transactional
def record_hall_payment(db: DB, poll_template_id: int, month: str, amount: int) -> DBResult[None]:
    """
    Записывает оплату зала за месяц.

    Args:
        poll_template_id: ID шаблона опроса
        month: Месяц в формате "YYYY-MM"
        amount: Сумма оплаты

    Returns:
        Success(None) или Failure с ошибкой SQLite, включая нарушения ограничений.
    """
    _check_month(month)
    db.conn.execute(
        """
        INSERT INTO hall_payments (poll_template_id, month, amount)
        VALUES (?, ?, ?)
        """,
        (poll_template_id, month, amount),
    )
    db.logger.info(
        "✅ Оплата зала записана: "
        f"poll_template_id={poll_template_id}, месяц={month}, сумма={amount}"
    )
    return Success(None)

@transactional
def record_hall_payment_atomic(
    db: DB,
    player_id: int,
    poll_template_id: int,
    month: str,
    amount: int,
    poll_name: str,
) -> DBResult[None]:
    """Аренда, списание из кассы и проводка за администратора — одна операция."""
    _check_month(month)
    # Повтор определяется залом и месяцем, а не плательщиком. Любое другое
    # ограничение (включая внешний ключ зала) передаём общему адаптеру.
    cursor = db.conn.execute(
        """INSERT INTO hall_payments (poll_template_id, month, amount)
           VALUES (?, ?, ?) ON CONFLICT(poll_template_id, month) DO NOTHING""",
        (poll_template_id, month, amount),
    )
    if cursor.rowcount == 0:
        return Failure(AlreadyExists("hall_payment", (poll_template_id, month)))

    change_fund_balance(db.conn, -amount)
    return _insert_transaction(
        db,
        player_id=player_id,
        amount=-amount,
        description=f"Оплата зала: {poll_name} ({month})",
        poll_template_id=poll_template_id,
        poll_name_snapshot=poll_name,
    )


@transactional
def create_game(
    db: DB,
    *,
    poll_id: str,
    kind: str,
    status: str,
    poll_template_id: int | None,
    poll_name_snapshot: str,
    question_snapshot: str,
    chat_id: int,
    poll_message_id: int,
    opened_at: str,
    game_date: str | None = None,
    place_snapshot: str | None = None,
    cost_snapshot: int = 0,
    cost_per_game_snapshot: int = 0,
    target_month_snapshot: str | None = None,
    options: list[str] | None = None,
    option_poll_names: list[str | None] | None = None,
    info_message_id: int | None = None,
    final_message_id: int | None = None,
    last_info_text: str = "⏳ Идёт сбор голосов...",
    poll_state: PollState | None = None,
) -> DBResult[None]:
    """Создаёт или обновляет запись игры/голосования."""
    db.conn.execute(
        """
        INSERT INTO games (
            poll_id, kind, status, poll_template_id, poll_name_snapshot,
            question_snapshot, chat_id, poll_message_id, info_message_id,
            final_message_id, opened_at, game_date, place_snapshot,
            cost_snapshot, cost_per_game_snapshot, options_json,
            option_poll_names_json, target_month_snapshot, last_info_text, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(poll_id) DO UPDATE SET
            kind = excluded.kind,
            status = excluded.status,
            poll_template_id = excluded.poll_template_id,
            poll_name_snapshot = excluded.poll_name_snapshot,
            question_snapshot = excluded.question_snapshot,
            chat_id = excluded.chat_id,
            poll_message_id = excluded.poll_message_id,
            info_message_id = COALESCE(excluded.info_message_id, games.info_message_id),
            final_message_id = COALESCE(excluded.final_message_id, games.final_message_id),
            opened_at = excluded.opened_at,
            game_date = excluded.game_date,
            place_snapshot = excluded.place_snapshot,
            cost_snapshot = excluded.cost_snapshot,
            cost_per_game_snapshot = excluded.cost_per_game_snapshot,
            options_json = excluded.options_json,
            option_poll_names_json = excluded.option_poll_names_json,
            target_month_snapshot = excluded.target_month_snapshot,
            last_info_text = excluded.last_info_text,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            _poll_id(poll_id),
            kind,
            status,
            poll_template_id,
            poll_name_snapshot,
            question_snapshot,
            chat_id,
            poll_message_id,
            info_message_id,
            final_message_id,
            opened_at,
            game_date,
            place_snapshot,
            cost_snapshot,
            cost_per_game_snapshot,
            json.dumps(options or [], ensure_ascii=False),
            json.dumps(option_poll_names or [], ensure_ascii=False),
            target_month_snapshot,
            last_info_text,
        ),
    )
    # После перезапуска игра и её кэш должны быть видны вместе.
    if poll_state is not None:
        return _save_state(db, POLL_STATE_KEY, poll_state)
    return Success(None)


@transactional
def update_game_info_message(
    db: DB,
    poll_id: str,
    *,
    info_message_id: int | None,
    last_info_text: str | None = None,
) -> DBResult[None]:
    """Обновляет ID информационного сообщения и кеш текста."""
    cursor = db.conn.execute(
        """
        UPDATE games
        SET info_message_id = ?,
            last_info_text = COALESCE(?, last_info_text),
            updated_at = CURRENT_TIMESTAMP
        WHERE poll_id = ?
        """,
        (info_message_id, last_info_text, _poll_id(poll_id)),
    )
    if cursor.rowcount == 0:
        return Failure(NotFound(entity="game", key=poll_id))
    return Success(None)

@transactional
def update_game_last_info_text(
    db: DB, poll_id: str, text: str, *, poll_state: PollState | None = None
) -> DBResult[None]:
    """Обновляет последний отправленный текст промежуточного сообщения."""
    cursor = db.conn.execute(
        """
        UPDATE games
        SET last_info_text = ?, updated_at = CURRENT_TIMESTAMP
        WHERE poll_id = ?
        """,
        (text, _poll_id(poll_id)),
    )
    if cursor.rowcount == 0:
        return Failure(NotFound(entity="game", key=poll_id))
    if poll_state is not None:
        return _save_state(db, POLL_STATE_KEY, poll_state)
    return Success(None)


@transactional
def close_game(
    db: DB,
    poll_id: str,
    *,
    status: str = "closed",
    closed_at: str,
    final_message_id: int | None = None,
) -> DBResult[None]:
    """Закрывает игру в БД."""
    return _close_game(db, poll_id, status, closed_at, final_message_id)


def _close_game(
    db: DB, poll_id: str, status: str, closed_at: str, final_message_id: int | None
) -> DBResult[None]:
    # Итоговое сообщение приходит после списания. Запись его ID не должна
    # вернуть в статистику игру, которую уже успели отменить.
    cursor = db.conn.execute(
        """
        UPDATE games
        SET status = ?,
            closed_at = ?,
            final_message_id = COALESCE(?, final_message_id),
            updated_at = CURRENT_TIMESTAMP
        WHERE poll_id = ? AND (status = 'open' OR (status = 'closed' AND ? = 'closed'))
        """,
        (status, closed_at, final_message_id, _poll_id(poll_id), status),
    )
    if cursor.rowcount == 0:
        match get_game(db, poll_id):
            case Failure(error):
                return Failure(error)
            case Success(game):
                return Failure(
                    InvariantViolation(
                        f"Нельзя изменить статус игры {poll_id} с {game['status']} на {status}"
                    )
                )
            case _:
                raise TypeError("get_game не вернула DBResult")
    return Success(None)


@transactional
def save_monthly_vote(db: DB, game_poll_id: str, player_id: int, option_ids: list[int]) \
    -> DBResult[None]:
    """Сохраняет выбор пользователя в месячном голосовании."""
    if not valid_option_ids(option_ids):
        return Failure(InvalidData("option_ids", "Ожидался список индексов вариантов"))
    db.conn.execute(
        """
        INSERT INTO monthly_poll_votes (game_poll_id, player_id, option_ids_json, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(game_poll_id, player_id) DO UPDATE SET
            option_ids_json = excluded.option_ids_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        (_poll_id(game_poll_id), player_id, json.dumps(option_ids)),
    )
    return Success(None)


@query
def load_monthly_votes(db: DB, game_poll_id: str) -> DBResult[MonthlyVotes]:
    """Возвращает все голоса либо ошибку, но никогда не частичный результат."""
    return read_monthly_votes(db.conn, _poll_id(game_poll_id))


def _make_game_info(row: sqlite3.Row) -> GameInfo:
    def optional_id(column: str) -> int | None:
        value = row[column]
        return None if value is None else _integer(value, f"games.{column}")
    return {
        "poll_id": _poll_id(row["poll_id"]),
        "kind": str(row["kind"]),
        "status": str(row["status"]),
        "poll_template_id": optional_id("poll_template_id"),
        "poll_name_snapshot": str(row["poll_name_snapshot"]),
        "question_snapshot": str(row["question_snapshot"]),
        "chat_id": _integer(row["chat_id"], "games.chat_id"),
        "poll_message_id": _integer(row["poll_message_id"], "games.poll_message_id"),
        "info_message_id": optional_id("info_message_id"),
        "final_message_id": optional_id("final_message_id"),
        "opened_at": str(row["opened_at"]),
        "closed_at": str(row["closed_at"]) if row["closed_at"] is not None else None,
        "game_date": str(row["game_date"]) if row["game_date"] is not None else None,
        "place_snapshot": str(row["place_snapshot"]) if row["place_snapshot"] is not None else None,
        "cost_snapshot": _integer(row["cost_snapshot"], "games.cost_snapshot"),
        "cost_per_game_snapshot": _integer(
            row["cost_per_game_snapshot"], "games.cost_per_game_snapshot"
        ),
        "options_json": str(row["options_json"]),
        "option_poll_names_json": str(row["option_poll_names_json"]),
        "last_info_text": str(row["last_info_text"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "target_month_snapshot": (
            str(row["target_month_snapshot"])
            if row["target_month_snapshot"] is not None
            else None
        ),
    }


@query
def get_game(db: DB, poll_id: str) -> DBResult[GameInfo]:
    """По конкретному ID ожидается существующая игра, даже если она уже закрыта."""
    row = db.conn.execute(
        "SELECT * FROM games WHERE poll_id = ?", (_poll_id(poll_id),)
    ).fetchone()
    if row is None:
        return Failure(NotFound("game", poll_id))
    return Success(_make_game_info(row))


@query
def get_open_games(db: DB) -> DBResult[list[GameInfo]]:
    """Возвращает все открытые игры."""
    rows = db.conn.execute(
        "SELECT * FROM games WHERE status = 'open' ORDER BY opened_at"
    ).fetchall()
    return Success([_make_game_info(row) for row in rows])


def _legacy_game_date(row: sqlite3.Row) -> str:
    try:
        opened_at = datetime.fromisoformat(row["opened_at"])
    except ValueError as error:
        raise _InvalidField(
            "games.opened_at",
            f"Неверное время открытия опроса {row['poll_id']!r}: {row['opened_at']!r}",
        ) from error
    return next_game_moscow(dict(row), opened_at).date().isoformat()


@query
def get_regular_games_for_date(
    db: DB, game_date: str, hall_id: PollTemplateId | None = None
) -> DBResult[list[ScheduledGame]]:
    """Ищет открытые и закрытые обычные игры на московскую дату."""
    _check_game_date_and_hall(game_date, hall_id)
    # Сохранённая дата не зависит от изменения или удаления шаблона. Для
    # старых опросов ближайшая игра по расписанию бывает через полную неделю.
    # Если SQLite не разобрал opened_at, передаём запись на явную проверку.
    rows = db.conn.execute(
        """
        SELECT g.*, t.game_day, t.game_hour_utc, t.game_minute_utc
        FROM games g LEFT JOIN poll_templates t ON t.id = g.poll_template_id
        WHERE g.kind = 'regular' AND g.status IN ('open', 'closed')
          AND (?2 IS NULL OR g.poll_template_id = ?2)
          AND (g.game_date = ?1 OR (
              g.game_date IS NULL AND t.id IS NOT NULL
              AND (date(g.opened_at, '+3 hours') BETWEEN date(?1, '-7 days') AND ?1
                   OR date(g.opened_at, '+3 hours') IS NULL)
          ))
        """,
        (game_date, hall_id),
    )
    games: list[ScheduledGame] = []
    for row in rows:
        game = _make_game_info(row)
        if game["game_date"] is None:
            game["game_date"] = _legacy_game_date(row)
        if game["game_date"] == game_date:
            games.append(
                ScheduledGame(
                    **game,
                    game_hour_utc=row["game_hour_utc"],
                    game_minute_utc=row["game_minute_utc"],
                )
            )
    return Success(games)


# Предварительный расчёт и подтверждение должны считать предыдущие возвраты
# по одной и той же паре: исходное списание и зал, в том числе удалённый.
_SUBSCRIPTION_DEBITS = """
    SELECT t.id, t.player_id, -t.amount AS paid, t.description, t.subscription_json,
           COUNT(r.id) AS previous_games, COALESCE(SUM(r.amount), 0) AS returned
    FROM transactions t LEFT JOIN transactions r
      ON r.refund_subscription_id = t.id AND r.poll_template_id IS ?
    WHERE t.amount < 0 AND t.description LIKE ?
"""


@read_snapshot
def get_cancellation_charges(
    db: DB, poll_id: str, hall_id: PollTemplateId | None, month: str
) -> DBResult[CancellationCharges]:
    """Состав игры и покупки абонементов с предыдущими возвратами за этот зал."""
    _check_month(month)
    if hall_id is not None:
        _integer(hall_id, "hall_id")
    rows = db.conn.execute(
        """
        SELECT player_id, charged_amount, charge_source, is_subscriber
        FROM game_participants WHERE game_poll_id = ? ORDER BY player_id
        """,
        (_poll_id(poll_id),),
    )
    participants: list[ParticipantCharge] = [
        {
            "player_id": _integer(row["player_id"], "game_participants.player_id"),
            "charged_amount": _integer(row["charged_amount"], "game_participants.charged_amount"),
            "charge_source": row["charge_source"],
            "is_subscriber": bool(row["is_subscriber"]),
        }
        for row in rows
    ]

    # Абонемент оплачен и теми, кто не записался на игру. Месяц берём из
    # описания, а не из даты покупки. У комбо одна проводка на несколько залов,
    # поэтому только прошлые возвраты ограничиваем залом. NULL не означает все залы.
    rows = db.conn.execute(
        _SUBSCRIPTION_DEBITS + " GROUP BY t.id ORDER BY t.id",
        (hall_id, f"Абонемент: % ({month})"),
    )
    subscriptions: list[SubscriptionDebit] = [
        {
            "id": _integer(row["id"], "transactions.id"),
            "player_id": _integer(row["player_id"], "transactions.player_id"),
            "paid": _integer(row["paid"], "transactions.paid"),
            "description": row["description"],
            "subscription_json": _subscription_json(
                row["subscription_json"], f"transactions[{row['id']}].subscription_json"
            ),
            "previous_games": _integer(row["previous_games"], "transactions.previous_games"),
            "returned": _integer(row["returned"], "transactions.returned"),
        }
        for row in rows
    ]
    return Success((participants, subscriptions))


def _credit_game_refund(
    db: DB,
    game_date: str,
    template_id: PollTemplateId | None,
    name: str,
    refund: GameRefund,
) -> DBResult[None]:
    player_id = _integer(refund.player_id, "player_id")
    amount = _integer(refund.amount, "amount")
    if amount <= 0:
        return Failure(InvalidData("amount", "Сумма возврата должна быть положительной"))

    kind = "разовая игра"
    if refund.subscription_id is not None:
        kind = "абонемент"
        debit_id = _integer(refund.subscription_id, "subscription_id")
        previous = _integer(refund.previously_returned, "previously_returned")
        # Между расчётом и подтверждением могли отменить другую игру.
        # Даже при той же цене абонемента это меняет округление следующей доли.
        debit = db.conn.execute(
            _SUBSCRIPTION_DEBITS + " AND t.id = ? AND t.player_id = ? GROUP BY t.id",
            (template_id, f"Абонемент: % ({game_date[:7]})", debit_id, player_id),
        ).fetchone()
        if debit is None:
            return Failure(NotFound("subscription", debit_id))
        if _integer(debit["returned"], "transactions.returned") != previous:
            return Failure(
                InvariantViolation(
                    f"Сумма предыдущих возвратов по списанию {debit_id} изменилась"
                )
            )

    # Конфликтом считаем только повтор за ту же игру тому же игроку.
    # Другие ограничения и сбои SQLite должен обработать владелец транзакции.
    cursor = db.conn.execute(
        """
        INSERT INTO transactions (
            player_id, amount, description, poll_template_id, poll_name_snapshot,
            refund_poll_id, refund_subscription_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(refund_poll_id, player_id) WHERE refund_poll_id IS NOT NULL DO NOTHING
        """,
        (
            player_id,
            amount,
            f"Возврат: {name} ({game_date}), {kind}",
            template_id,
            name,
            refund.poll_id,
            refund.subscription_id,
        ),
    )
    if cursor.rowcount == 0:
        return Failure(AlreadyExists("refund", (refund.poll_id, player_id)))
    return _update_player_balance(db, player_id, amount)


type _CancelledGames = dict[str, tuple[PollTemplateId | None, str]]


@transactional
def refund_closed_games_atomic(
    db: DB,
    game_date: str,
    hall_id: PollTemplateId | None,
    poll_ids: tuple[str, ...],
    refunds: tuple[GameRefund, ...],
) -> DBResult[None]:
    """Отменяет закрытые игры и зачисляет возвраты без изменения кассы и аренды."""
    skip = _game_skip(game_date, hall_id)
    if not poll_ids:
        return Failure(InvalidData("poll_ids", "Не указаны игры для отмены"))

    games: _CancelledGames = {}
    for poll_id in poll_ids:
        # Для старых игр поиск восстановил дату по расписанию. Фиксируем её
        # только при отмене, не заменяя дату, уже сохранённую в истории.
        row = db.conn.execute(
            """
            UPDATE games SET status = 'cancelled', game_date = ?1, updated_at = CURRENT_TIMESTAMP
            WHERE poll_id = ?2 AND kind = 'regular' AND status = 'closed'
              AND (game_date IS NULL OR game_date = ?1)
              AND (?3 IS NULL OR poll_template_id = ?3)
            RETURNING poll_template_id, poll_name_snapshot
            """,
            (game_date, _poll_id(poll_id), hall_id),
        ).fetchone()
        if row is None:
            exists = db.conn.execute(
                "SELECT 1 FROM games WHERE poll_id = ?", (poll_id,)
            ).fetchone()
            if exists is None:
                return Failure(NotFound("game", poll_id))
            return Failure(InvariantViolation(f"Игра {poll_id} уже отменена или изменилась"))
        games[poll_id] = row["poll_template_id"], row["poll_name_snapshot"]

    for refund in refunds:
        game = games.get(_poll_id(refund.poll_id))
        if game is None:
            return Failure(InvalidData("poll_id", f"Игра {refund.poll_id} не входит в отмену"))
        template_id, name = game
        match _credit_game_refund(db, game_date, template_id, name, refund):
            case Success(None):
                continue
            case Failure(error):
                return Failure(error)
            case _:
                raise TypeError("_credit_game_refund должна вернуть DBResult[None]")

    # Уже существующее исключение не означает, что деньги были возвращены.
    db.conn.execute(_INSERT_GAME_SKIP, skip)
    return Success(None)


@query
def get_open_game_by_template_id(db: DB, poll_template_id: int) -> DBResult[GameInfo | None]:
    """Перед созданием опроса отсутствие открытой игры — нормальный результат."""
    row = db.conn.execute(
        """
        SELECT *
        FROM games
        WHERE status = 'open'
            AND kind = 'regular'
            AND poll_template_id = ?
        ORDER BY opened_at DESC
        LIMIT 1
        """,
        (poll_template_id,),
    ).fetchone()

    return Success(_make_game_info(row) if row is not None else None)


@query
def get_open_monthly_game(db: DB) -> DBResult[GameInfo | None]:
    """Возвращает открытый месячный опрос или Success(None)."""
    row = db.conn.execute(
        """
        SELECT *
        FROM games
        WHERE status = 'open' AND kind = 'monthly_subscription'
        ORDER BY opened_at DESC
        LIMIT 1
        """
    ).fetchone()
    return Success(_make_game_info(row) if row is not None else None)


@query
def get_monthly_game_by_target_month(
    db: DB, target_month: str
) -> DBResult[GameInfo | None]:
    """Последний опрос за месяц абонемента, независимо от статуса и месяца открытия."""
    _check_month(target_month, "target_month")
    row = db.conn.execute(
        """
        SELECT * FROM games
        WHERE kind = 'monthly_subscription' AND target_month_snapshot = ?
        ORDER BY opened_at DESC
        LIMIT 1
        """,
        (target_month,),
    ).fetchone()
    return Success(_make_game_info(row) if row is not None else None)


@transactional
def save_game_participants(
    db: DB, game_poll_id: str, participants: list[GameParticipant]
) -> DBResult[None]:
    """Сохраняет состав и финансовый итог игры."""
    return _save_game_participants(db, game_poll_id, participants)


def _save_game_participants(
    db: DB, game_poll_id: str, participants: list[GameParticipant]
) -> DBResult[None]:
    db.conn.execute(
        "DELETE FROM game_participants WHERE game_poll_id = ?", (_poll_id(game_poll_id),)
    )
    for participant in participants:
        db.conn.execute(
            """
            INSERT INTO game_participants (
                game_poll_id, player_id, roster_bucket, sort_order,
                is_subscriber, is_guest, guest_free_reason,
                charged_amount, charge_source, balance_before, balance_after
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                game_poll_id,
                participant["player_id"],
                participant["roster_bucket"],
                participant["sort_order"],
                1 if participant.get("is_subscriber") else 0,
                1 if participant.get("is_guest") else 0,
                participant.get("guest_free_reason", "none"),
                _integer(participant.get("charged_amount", 0), "game_participants.charged_amount"),
                participant.get("charge_source", "none"),
                participant.get("balance_before"),
                participant.get("balance_after"),
            ),
        )
    return Success(None)


@transactional
def finalize_regular_game(
    db: DB,
    poll_id: str,
    *,
    closed_at: str,
    poll_template_id: PollTemplateId | None,
    poll_name: str,
    description: str,
    participants: list[GameParticipant],
    poll_state: PollState,
) -> DBResult[None]:
    """Фиксирует все разовые списания, состав и закрытие одной игры."""
    match get_game(db, poll_id):
        case Failure(error):
            return Failure(error)
        case Success({"kind": "regular", "status": "open"}):
            pass
        case Success(_):
            return Failure(InvariantViolation(f"Нет открытой обычной игры {poll_id}"))
        case _:
            raise TypeError("get_game не вернула DBResult")

    for row in participants:
        if row.get("charge_source") != "single_game":
            continue
        player_id = row["player_id"]
        amount = _integer(row.get("charged_amount"), "game_participants.charged_amount")
        # Отчёт и история должны относиться к тому же остатку, от которого
        # рассчитано списание. При изменении счёта откатываем всю игру.
        match _get_player_balance(db, player_id):
            case Failure(error):
                return Failure(error)
            case Success(balance):
                if (
                    amount <= 0
                    or balance != row.get("balance_before")
                    or balance - amount != row.get("balance_after")
                ):
                    return Failure(
                        InvariantViolation(
                            f"Неверное списание для игрока {player_id} в игре {poll_id}"
                        )
                    )
            case _:
                raise TypeError("_get_player_balance не вернула DBResult")
        match _update_player_and_transaction(
            db, player_id, -amount, description, poll_template_id, poll_name
        ):
            case Failure(error):
                return Failure(error)
            case Success(None):
                continue
            case _:
                raise TypeError(
                    "_update_player_and_transaction должна вернуть DBResult[None]"
                )

    return (
        _save_game_participants(db, poll_id, participants)
        .bind(lambda _: _close_game(db, poll_id, "closed", closed_at, None))
        .bind(lambda _: _save_state(db, POLL_STATE_KEY, poll_state))
    )


@query
def count_player_regular_participations(db: DB, player_id: int) -> DBResult[int]:
    """Считает прошлые участия игрока в regular-играх в main/reserve."""
    row = db.conn.execute(
        """
        SELECT COUNT(*)
        FROM game_participants gp
        JOIN games g ON g.poll_id = gp.game_poll_id
        WHERE gp.player_id = ?
            AND g.kind = 'regular'
            AND g.status = 'closed'
            AND gp.roster_bucket IN ('main', 'reserve')
        """,
        (player_id,),
    ).fetchone()
    return Success(row[0])

# --- Stats

def _month_bounds(month: str) -> tuple[str | None, str | None]:
    # Отсутствие фильтра и опечатка в месяце — не одно и то же. Иначе
    # некорректная дата незаметно превращала отчёт за месяц в отчёт за всё время.
    if month == "":
        return None, None
    _check_month(month)
    return f"{month}-01", f"{_shift_month(month, 1)}-01"


def _check_month(month: str, field: str = "month") -> None:
    try:
        date.fromisoformat(f"{month}-01")
    except ValueError as error:
        raise _InvalidField(field, "Ожидался месяц в формате YYYY-MM") from error


def _shift_month(month: str, delta: int) -> str:
    """Сдвигает месяц ``YYYY-MM`` на delta месяцев."""
    year_str, month_str = month.split("-")
    year = int(year_str)
    month_num = int(month_str)
    month_index = year * 12 + (month_num - 1) + delta
    shifted_year = month_index // 12
    shifted_month = month_index % 12 + 1
    return f"{shifted_year:04d}-{shifted_month:02d}"


def _stats_from_row(row: sqlite3.Row, balance: int) -> PlayerStats:
    return {
        "games_total": row["games_total"],
        "main_count": row["main_count"],
        "reserve_count": row["reserve_count"],
        "booked_count": row["booked_count"],
        "subscription_games": row["subscription_games"],
        "single_game_count": row["single_game_count"],
        "single_game_sum": row["single_game_sum"],
        "balance": balance,
    }

@read_snapshot
def get_single_game_income_stats(
    db: DB, months_back: int = 3, before_month: str = ""
) -> DBResult[SingleGameIncomeStats]:
    """
    Возвращает средний доход с разовых игроков по закрытым платным играм.

    Статистика считается только по regular-играм с положительной стоимостью
    аренды. Игроки из листа ожидания не учитываются в доходе с разовых.
    """
    months_back = max(months_back, 1)
    before = before_month or datetime.now(UTC).strftime("%Y-%m")
    _check_month(before, "before_month")
    start_month = _shift_month(before, -months_back)
    params = [f"{start_month}-01", f"{before}-01"]
    base_where = """
        g.kind = 'regular'
        AND g.status = 'closed'
        AND g.cost_per_game_snapshot > 0
        AND g.closed_at >= ?
        AND g.closed_at < ?
    """
    join_sql = """
        LEFT JOIN game_participants gp
            ON gp.game_poll_id = g.poll_id
            AND gp.charge_source = 'single_game'
            AND gp.roster_bucket != 'booked'
    """
    global_row = db.conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT g.poll_id) AS games_count,
            COUNT(gp.player_id) AS single_game_charges,
            COALESCE(SUM(gp.charged_amount), 0) AS single_game_sum
        FROM games g
        {join_sql}
        WHERE {base_where}
        """,
        params,
    ).fetchone()
    hall_rows = db.conn.execute(
        f"""
        SELECT
            g.poll_template_id,
            COUNT(DISTINCT g.poll_id) AS games_count,
            COUNT(gp.player_id) AS single_game_charges,
            COALESCE(SUM(gp.charged_amount), 0) AS single_game_sum
        FROM games g
        {join_sql}
        WHERE {base_where}
            AND g.poll_template_id IS NOT NULL
        GROUP BY g.poll_template_id
        """,
        params,
    ).fetchall()

    def build_row(row: sqlite3.Row) -> SingleGameIncomeRow:
        games_count = row["games_count"]
        single_game_sum = row["single_game_sum"]
        return {
            "games_count": games_count,
            "single_game_charges": row["single_game_charges"],
            "single_game_sum": single_game_sum,
            "avg_income_per_game": (
                single_game_sum / games_count if games_count > 0 else 0.0
            ),
        }

    return Success({
        "global": build_row(global_row),
        "by_poll_template_id": {
            row["poll_template_id"]: build_row(row) for row in hall_rows
        },
    })


# В знаменатель средних входят все закрытые игры, включая игры без участников.
# COUNT(gp.player_id) не считает пустую строку, добавленную LEFT JOIN.
_CLOSED_GAME_STATS = """
    SELECT COUNT(DISTINCT g.poll_id) AS games_count,
           COUNT(DISTINCT gp.player_id) AS unique_players,
           COUNT(gp.player_id) AS interested,
           COUNT(*) FILTER (WHERE gp.roster_bucket = 'main') AS main_count,
           COUNT(*) FILTER (WHERE gp.charge_source = 'subscription') AS subscription_uses,
           COUNT(*) FILTER (WHERE gp.charge_source = 'single_game') AS single_game_charges,
           COALESCE(SUM(gp.charged_amount) FILTER (WHERE gp.charge_source = 'single_game'), 0)
               AS single_game_sum
    FROM games g
    LEFT JOIN game_participants gp ON gp.game_poll_id = g.poll_id
    WHERE g.kind = 'regular' AND g.status = 'closed'
"""


@read_snapshot
def get_stats_summary(db: DB, month: str = "") -> DBResult[GamePollStatsSummary]:
    """Сводная статистика по regular-играм."""
    start, end = _month_bounds(month)
    game_filter = monthly_filter = tx_filter = hall_filter = ""
    params: tuple[str, ...] = ()
    if start and end:
        params = (start, end)
        game_filter = "AND g.closed_at >= ? AND g.closed_at < ?"
        monthly_filter = "AND opened_at >= ? AND opened_at < ?"
        tx_filter = "AND created_at >= ? AND created_at < ?"
        hall_filter = "WHERE paid_at >= ? AND paid_at < ?"

    stats = db.conn.execute(_CLOSED_GAME_STATS + game_filter, params).fetchone()
    games_count = stats["games_count"]
    monthly_polls = db.conn.execute(
        f"SELECT COUNT(*) FROM games WHERE kind = 'monthly_subscription' {monthly_filter}",
        params,
    ).fetchone()[0]
    # Возврат за отменённую игру меняет личный баланс, но не пополняет кассу.
    topups_sum = db.conn.execute(
        f"""SELECT COALESCE(SUM(amount), 0) FROM transactions
            WHERE amount > 0 AND refund_poll_id IS NULL {tx_filter}""",
        params,
    ).fetchone()[0]
    hall_payments_sum = db.conn.execute(
        f"SELECT COALESCE(SUM(amount), 0) FROM hall_payments {hall_filter}", params
    ).fetchone()[0]
    return Success({
        "games_count": games_count,
        "unique_players": stats["unique_players"],
        "avg_main": stats["main_count"] / games_count if games_count else 0.0,
        "avg_interest": stats["interested"] / games_count if games_count else 0.0,
        "subscription_uses": stats["subscription_uses"],
        "single_game_charges": stats["single_game_charges"],
        "single_game_sum": stats["single_game_sum"],
        "topups_sum": topups_sum,
        "hall_payments_sum": hall_payments_sum,
        "fund_balance": read_fund_balance(db.conn),
        "monthly_polls": monthly_polls,
    })


@read_snapshot
def get_poll_stats(db: DB, poll_template_id: int, month: str = "") \
    -> DBResult[GamePollStats]:
    """Статистика по одному залу."""
    start, end = _month_bounds(month)
    filter_sql = ""
    params: list[int | str] = [poll_template_id]
    if start and end:
        filter_sql = "AND g.closed_at >= ? AND g.closed_at < ?"
        params.extend([start, end])
    last = db.conn.execute(
        f"""
        SELECT g.poll_name_snapshot, g.closed_at
        FROM games g
        WHERE g.kind = 'regular' AND g.status = 'closed'
            AND g.poll_template_id = ? {filter_sql}
        ORDER BY g.closed_at DESC LIMIT 1
        """,
        params,
    ).fetchone()
    stats = db.conn.execute(
        _CLOSED_GAME_STATS + f"AND g.poll_template_id = ? {filter_sql}", params
    ).fetchone()
    games_count = stats["games_count"]
    return Success({
        "games_count": games_count,
        "unique_players": stats["unique_players"],
        "avg_main": stats["main_count"] / games_count if games_count else 0.0,
        "avg_interest": stats["interested"] / games_count if games_count else 0.0,
        "subscription_uses": stats["subscription_uses"],
        "single_game_sum": stats["single_game_sum"],
        "last_game": last["closed_at"] if last else None,
        "poll_name_snapshot": last["poll_name_snapshot"] if last else "",
    })

@read_snapshot
def get_player_stats(
    db: DB,
    player_id: int,
    month: str = "",
) -> DBResult[PlayerStats]:
    """Статистика по игроку."""
    start, end = _month_bounds(month)
    filter_sql = ""
    params: list[int | str] = [player_id]
    if start and end:
        filter_sql = "AND g.closed_at >= ? AND g.closed_at < ?"
        params.extend([start, end])
    row = db.conn.execute(
        f"""
        SELECT
            COUNT(*) AS games_total,
            COUNT(*) FILTER (WHERE gp.roster_bucket = 'main') AS main_count,
            COUNT(*) FILTER (WHERE gp.roster_bucket = 'reserve') AS reserve_count,
            COUNT(*) FILTER (WHERE gp.roster_bucket = 'booked') AS booked_count,
            COUNT(*) FILTER (WHERE gp.charge_source = 'subscription') AS subscription_games,
            COUNT(*) FILTER (WHERE gp.charge_source = 'single_game') AS single_game_count,
            COALESCE(SUM(gp.charged_amount) FILTER (WHERE gp.charge_source = 'single_game'), 0)
                AS single_game_sum
        FROM game_participants gp
        JOIN games g ON g.poll_id = gp.game_poll_id
        WHERE gp.player_id = ? AND g.kind = 'regular' AND g.status = 'closed' {filter_sql}
        """,
        params,
    ).fetchone()
    # COUNT без GROUP BY возвращает строку и для игрока без участий.
    # Отсутствие самого игрока определяет запрос баланса, не число игр.
    return _get_player_balance(db, player_id).map(lambda balance: _stats_from_row(row, balance))
