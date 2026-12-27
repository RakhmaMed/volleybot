"""Одинаковые правила для кассы при подготовке базы и в обоих SQLite API."""

import re
import sqlite3

FUND_BALANCE_KEY = "fund_balance"


class FundBalanceError(sqlite3.DatabaseError):
    """Обязательный остаток отсутствует или не является целой суммой."""


def _parse_balance(value: object) -> int:
    # Касса хранится как TEXT. CAST('12.50' AS INTEGER) потерял бы копейки,
    # а int() без проверки принял бы даже BLOB или строку с подчёркиваниями.
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            # Python ограничивает длину десятичной строки при преобразовании.
            pass
    raise FundBalanceError("fund_balance должен содержать целое число")


def read_fund_balance(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT value FROM kv_store WHERE key = ?", (FUND_BALANCE_KEY,)
    ).fetchmany(2)
    if not rows:
        raise FundBalanceError("Отсутствует обязательная запись fund_balance")
    if len(rows) != 1:
        raise FundBalanceError("Найдено несколько записей fund_balance")
    return _parse_balance(rows[0][0])


def change_fund_balance(conn: sqlite3.Connection, amount: int) -> int:
    """Читает и меняет остаток внутри транзакции вызывающей операции."""
    # Блокировка на запись нужна до чтения, иначе можно затереть чужой платёж.
    # Только create_database вправе создать кассу с начальным остатком.
    if not conn.in_transaction:
        raise sqlite3.ProgrammingError("Для изменения fund_balance нужна транзакция")
    balance = read_fund_balance(conn) + amount
    cursor = conn.execute(
        "UPDATE kv_store SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?",
        (str(balance), FUND_BALANCE_KEY),
    )
    if cursor.rowcount != 1:
        raise FundBalanceError("Не удалось обновить единственную запись fund_balance")
    return balance
