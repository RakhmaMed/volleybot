"""Жизненный цикл файла SQLite. Бот открывает только готовые базы."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

SCHEMA_VERSION = 11
APPLICATION_ID = 0x56424F54  # VBOT: одной версии недостаточно для опознания файла.
FUND_BALANCE_KEY = "fund_balance"

# Разрешённые данные в порядке зависимостей. Не копируем чужие таблицы,
# триггеры или переписку. У старых файлов порядок колонок после ALTER разный.
_COLUMNS = {
    "kv_store": "key value updated_at",
    "players": "id name fullname ball_donate is_guest balance updated_at",
    "poll_templates": (
        "id name place message open_day open_hour_utc open_minute_utc game_day "
        "game_hour_utc game_minute_utc cost cost_per_game enabled created_at updated_at"
    ),
    "poll_subscriptions": "poll_template_id user_id",
    "transactions": (
        "id player_id amount description subscription_json refund_poll_id "
        "refund_subscription_id poll_template_id poll_name_snapshot created_at"
    ),
    "hall_payments": "id poll_template_id month amount paid_at",
    "games": (
        "poll_id kind status poll_template_id poll_name_snapshot question_snapshot "
        "chat_id poll_message_id info_message_id final_message_id opened_at closed_at "
        "game_date place_snapshot cost_snapshot cost_per_game_snapshot options_json "
        "option_poll_names_json target_month_snapshot last_info_text created_at updated_at"
    ),
    "game_participants": (
        "game_poll_id player_id roster_bucket sort_order is_subscriber is_guest "
        "guest_free_reason charged_amount charge_source balance_before balance_after created_at"
    ),
    "monthly_poll_votes": "game_poll_id player_id option_ids_json updated_at",
    "game_skips": "game_date poll_template_id",
}


def _file_uri(path: str | Path, *, readonly: bool) -> str:
    file = Path(path)
    if not file.is_file():
        raise sqlite3.OperationalError(
            f"Файл БД не найден: {file}. Проверьте путь и том."
        )
    # mode=rw, в отличие от обычного connect(path), не создаст файл даже
    # при исчезновении тома между проверкой пути и открытием.
    return file.absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rw")


def open_existing(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """Открывает готовый файл без DDL. Закрывает соединение вызывающий код."""
    conn = sqlite3.connect(_file_uri(path, readonly=readonly), uri=True)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if version != SCHEMA_VERSION or app_id != APPLICATION_ID:
            raise sqlite3.DatabaseError(
                f"{path}: ожидается БД VolleyBot v{SCHEMA_VERSION}, "
                f"получено user_version={version}, application_id={app_id}. "
                "Для старой БД подготовьте копию через python -m src.db_admin prepare."
            )
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    except BaseException:
        conn.close()
        raise


def _column_plan(version: int, columns: dict[str, set[str]]) -> dict[str, str]:
    """Выбирает общие поля по именам; только известные старые поля могут отсутствовать."""
    optional: dict[str, set[str]] = {}
    if version < 10:
        optional["transactions"] = {
            "subscription_json",
            "refund_poll_id",
            "refund_subscription_id",
        }
    if version == 8:
        # До появления гостей для всех участников действовали обычные правила.
        optional["players"] = {"is_guest"}
        optional["game_participants"] = {"is_guest", "guest_free_reason"}

    errors = []
    plan = {}
    for table, names in _COLUMNS.items():
        if table not in columns:
            if table != "game_skips" or version >= 10:
                errors.append(f"missing table: {table}")
            continue
        actual = columns[table]
        expected = names.split()
        missing = set(expected) - actual - optional.get(table, set())
        unexpected = actual.difference(expected)
        if missing:
            errors.append(f"{table}: missing columns {sorted(missing)}")
        if unexpected:
            errors.append(f"{table}: unexpected columns {sorted(unexpected)}")
        plan[table] = ", ".join(name for name in expected if name in actual)
    if errors:
        raise sqlite3.DatabaseError("Incompatible DB schema: " + "; ".join(errors))
    return plan


def _check_tables(
    conn: sqlite3.Connection, schema: str, version: int
) -> dict[str, str]:
    tables = {
        row[0]
        for row in conn.execute(
            f"SELECT name FROM {schema}.sqlite_schema WHERE type='table'"
        )
    }
    columns = {}
    for table in _COLUMNS.keys() & tables:
        info = conn.execute(f"PRAGMA {schema}.table_info({table})").fetchall()
        columns[table] = {row[1] for row in info}
        if table == "poll_templates" and [row[1] for row in info if row[5]] != ["id"]:
            raise sqlite3.DatabaseError("poll_templates: primary key must be id")
    return _column_plan(version, columns)


def validate_database(path: str | Path) -> None:
    """Проверяет версию и структуру без исправлений даже при обнаружении ошибки."""
    with closing(open_existing(path, readonly=True)) as conn:
        _check_tables(conn, "main", SCHEMA_VERSION)


@contextmanager
def _new_database(path: str | Path) -> Iterator[sqlite3.Connection]:
    destination = Path(path).absolute()
    # Старый WAL или журнал рядом с новым файлом может быть принят SQLite
    # за часть новой базы. Не удаляем его и не пытаемся восстановить наугад.
    for suffix in ("", "-wal", "-shm", "-journal"):
        existing = destination.with_name(destination.name + suffix)
        if existing.exists():
            raise FileExistsError(f"Файл уже существует: {existing}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Временный файл на том же разделе. При ошибке не оставляем частично
    # подготовленную БД, а при гонке не заменяем уже появившийся файл.
    with TemporaryDirectory(dir=destination.parent) as directory:
        stage = Path(directory) / "new.db"
        stage.touch(mode=0o600)
        with closing(sqlite3.connect(stage.as_uri(), uri=True)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
            conn.executescript("BEGIN;\n" + ddl)
            yield conn
            conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        validate_database(stage)
        os.link(stage, destination)


def create_database(path: str | Path) -> None:
    """Только новая БД начинает с нулевой кассы."""
    with _new_database(path) as conn:
        conn.execute(
            "INSERT INTO kv_store(key, value) VALUES (?, '0')", (FUND_BALANCE_KEY,)
        )


def prepare_database(source: str | Path, destination: str | Path) -> None:
    """Переносит игровые данные из одного снимка старой БД в новый файл."""
    uri = _file_uri(source, readonly=True)
    with _new_database(destination) as conn:
        conn.execute("ATTACH DATABASE ? AS legacy", (uri,))
        version = conn.execute("PRAGMA legacy.user_version").fetchone()[0]
        if version not in (8, 9, 10):
            raise sqlite3.DatabaseError(
                f"Неподдерживаемая исходная версия БД: {version}"
            )
        plan = _check_tables(conn, "legacy", version)
        for table, fields in plan.items():
            conn.execute(
                f"INSERT INTO main.{table} ({fields}) SELECT {fields} FROM legacy.{table}"
            )
        if not conn.execute(
            "SELECT 1 FROM kv_store WHERE key = ?", (FUND_BALANCE_KEY,)
        ).fetchone():
            raise sqlite3.DatabaseError("В исходной БД отсутствует fund_balance")

        # После удаления последней записи последовательность может быть больше
        # MAX(id). Не выдаём повторно старый идентификатор зала или проводки.
        conn.execute("DELETE FROM main.sqlite_sequence")
        conn.execute("""
            INSERT INTO main.sqlite_sequence(name, seq)
            SELECT name, seq FROM legacy.sqlite_sequence
            WHERE name IN ('poll_templates', 'transactions', 'hall_payments')
        """)
