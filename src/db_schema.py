"""Жизненный цикл файла SQLite. Бот открывает только готовые базы."""

import os
import re
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from .db_fund import FUND_BALANCE_KEY, read_fund_balance

SCHEMA_VERSION = 12
APPLICATION_ID = 0x56424F54  # VBOT: одной версии недостаточно для опознания файла.
_SCHEMA_FILE = Path(__file__).with_suffix(".sql")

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


def open_existing(
    path: str | Path, *, readonly: bool = False, startup: bool = False
) -> sqlite3.Connection:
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
        if startup:
            # На старте проверяем метаданные и одну запись по ключу, а не всю
            # историю. Повторять даже это в каждом обработчике не нужно.
            _check_tables(conn, "main", SCHEMA_VERSION)
            read_fund_balance(conn)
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


def _ddl_tokens(sql: str) -> tuple[str, ...]:
    # PRAGMA не показывают CHECK и условия частичных индексов. Сравниваем
    # их DDL без различий в отступах, но с точным содержимым строковых литералов.
    tokens = re.findall(r"'(?:[^']|'')*'|\w+|\S", sql)
    return tuple(t if t.startswith("'") else t.lower() for t in tokens)


def _schema_snapshot(conn: sqlite3.Connection) -> dict[str, object]:
    """Снимок структуры без данных, номеров страниц и порядка создания индексов."""
    objects: dict[str, object] = {}
    tables = conn.execute("""
        SELECT name, sql FROM sqlite_schema
        WHERE type = 'table' AND name NOT GLOB 'sqlite_*'
    """)
    for table, ddl in tables:
        objects[f"таблица {table}"] = _ddl_tokens(ddl)
        for column in conn.execute("SELECT * FROM pragma_table_xinfo(?)", (table,)):
            objects[f"колонка {table}.{column[1]}"] = column
        keys = conn.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,))
        objects[f"внешние ключи {table}"] = keys.fetchall()

        # index_list включает и неявные UNIQUE/PRIMARY KEY. index_xinfo даёт
        # порядок полей, ASC/DESC и правила сравнения, в отличие от index_info.
        indexes = conn.execute("SELECT * FROM pragma_index_list(?)", (table,))
        for _, name, unique, origin, partial in indexes:
            fields = conn.execute("SELECT * FROM pragma_index_xinfo(?)", (name,))
            definition = None
            if partial:
                sql = conn.execute(
                    "SELECT sql FROM sqlite_schema WHERE type = 'index' AND name = ?",
                    (name,),
                ).fetchone()[0]
                definition = _ddl_tokens(sql)
            objects[f"индекс {name}"] = (
                table,
                unique,
                origin,
                fields.fetchall(),
                definition,
            )
    return objects


@cache
def _expected_schema() -> dict[str, object]:
    # Источник истины тот же, что у create. DDL исполняется только в памяти,
    # в кэш попадают метаданные эталона, а не открытое соединение или данные.
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(_SCHEMA_FILE.read_text(encoding="utf-8"))
        return _schema_snapshot(conn)


def _schema_errors(expected: dict[str, object], actual: dict[str, object]) -> list[str]:
    errors = [f"отсутствует {key}" for key in sorted(expected.keys() - actual.keys())]
    errors.extend(
        f"лишний объект: {key}" for key in sorted(actual.keys() - expected.keys())
    )
    errors.extend(
        f"изменено определение: {key}"
        for key in sorted(expected.keys() & actual.keys())
        if expected[key] != actual[key]
    )
    return errors


def _data_errors(conn: sqlite3.Connection) -> list[str]:
    errors = []
    try:
        read_fund_balance(conn)
    except sqlite3.Error as error:
        errors.append(str(error))

    # Обычный UNIQUE допускает несколько NULL. Проверяем и сами строки:
    # при потере частичного индекса важно отличать риск дубля от уже случившегося.
    checks = (
        ("integrity_check", "PRAGMA integrity_check", [("ok",)]),
        ("foreign_key_check", "PRAGMA foreign_key_check", []),
        (
            "poll_templates: если cost_per_game = 0, то cost тоже должен быть 0",
            """SELECT 'id=' || id, name, 'cost=' || cost, 'cost_per_game=' || cost_per_game
               FROM poll_templates WHERE cost_per_game = 0 AND cost != 0 ORDER BY id""",
            [],
        ),
        (
            "дубль game_skips на все залы (rowid)",
            """SELECT MIN(rowid), MAX(rowid) FROM game_skips NOT INDEXED
               WHERE poll_template_id IS NULL
               GROUP BY game_date HAVING COUNT(*) > 1""",
            [],
        ),
        (
            "дубль возврата за игру одному игроку (id проводок)",
            """SELECT MIN(id), MAX(id) FROM transactions NOT INDEXED
               WHERE refund_poll_id IS NOT NULL
               GROUP BY refund_poll_id, player_id HAVING COUNT(*) > 1""",
            [],
        ),
    )
    for name, sql, expected in checks:
        try:
            rows = conn.execute(sql).fetchall()
        except sqlite3.Error as error:
            errors.append(f"{name}: {error}")
        else:
            if rows != expected:
                details = "; ".join(", ".join(map(str, row)) for row in rows)
                errors.append(f"{name}: {details or 'нет результата'}")
    return errors


def validate_database(path: str | Path) -> None:
    """Полная проверка одного снимка перед переключением, без исправлений."""
    with (
        closing(open_existing(path, readonly=True)) as source,
        closing(sqlite3.connect(":memory:")) as conn,
    ):
        # В SQLite 3.55 integrity_check на mode=ro пропускает нарушения CHECK.
        # Постраничная копия сохраняет индексы и учитывает WAL. На диске файл
        # по-прежнему открыт только для чтения, а все проверки видят один снимок.
        source.backup(conn)
        errors = _schema_errors(_expected_schema(), _schema_snapshot(conn))
        errors.extend(_data_errors(conn))
        if errors:
            raise sqlite3.DatabaseError(f"{path}: " + "; ".join(errors))


@contextmanager
def new_database_file(path: str | Path) -> Generator[Path]:
    """Публикует закрытый файл SQLite только при успешном выходе из блока."""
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
        stage = Path(directory) / destination.name
        stage.touch(mode=0o600)
        yield stage
        os.link(stage, destination)


@contextmanager
def _new_database(path: str | Path) -> Generator[sqlite3.Connection]:
    with new_database_file(path) as stage:
        with closing(sqlite3.connect(stage.as_uri(), uri=True)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            ddl = _SCHEMA_FILE.read_text(encoding="utf-8")
            conn.executescript("BEGIN;\n" + ddl)
            yield conn
            conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        validate_database(stage)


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
        if version not in (8, 9, 10, 11):
            raise sqlite3.DatabaseError(
                f"Неподдерживаемая исходная версия БД: {version}"
            )
        if version >= 11:
            app_id = conn.execute("PRAGMA legacy.application_id").fetchone()[0]
            if app_id != APPLICATION_ID:
                raise sqlite3.DatabaseError(
                    f"{source}: ожидается БД VolleyBot, получено application_id={app_id}"
                )
        plan = _check_tables(conn, "legacy", version)
        for table, fields in plan.items():
            conn.execute(
                f"INSERT INTO main.{table} ({fields}) SELECT {fields} FROM legacy.{table}"
            )

        # После удаления последней записи последовательность может быть больше
        # MAX(id). Не выдаём повторно старый идентификатор зала или проводки.
        conn.execute("DELETE FROM main.sqlite_sequence")
        conn.execute("""
            INSERT INTO main.sqlite_sequence(name, seq)
            SELECT name, seq FROM legacy.sqlite_sequence
            WHERE name IN ('poll_templates', 'transactions', 'hall_payments')
        """)
