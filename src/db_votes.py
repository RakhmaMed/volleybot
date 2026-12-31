"""Общие правила чтения месячных голосов для обоих SQLite API."""

import json
import sqlite3
from collections.abc import Iterable
from typing import TypeGuard

from returns.result import Failure, Result, Success

from .types import InvalidData, MonthlyVotes, PlayerId


def valid_option_ids(value: object) -> TypeGuard[list[int]]:
    # [] — отзыв голоса. В Python bool является подклассом int, но JSON true
    # нельзя превращать в выбор зала с индексом 1.
    return isinstance(value, list) and all(
        type(option) is int and option >= 0 for option in value
    )


def _decode_votes(
    rows: Iterable[tuple[PlayerId, str]],
) -> Result[MonthlyVotes, InvalidData]:
    votes: MonthlyVotes = {}
    for player_id, raw in rows:
        try:
            options = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            options = None
        if not valid_option_ids(options):
            # Не отдаём даже корректные голоса: потеря одного участника меняет
            # стоимость абонемента у остальных. Содержимое JSON в лог не выводим.
            return Failure(
                InvalidData(
                    "monthly_poll_votes.option_ids_json",
                    f"Некорректные варианты ответа игрока {player_id}",
                )
            )
        votes[player_id] = options
    return Success(votes)


def read_monthly_votes(
    conn: sqlite3.Connection, game_poll_id: str
) -> Result[MonthlyVotes, InvalidData]:
    rows = conn.execute(
        "SELECT player_id, option_ids_json FROM monthly_poll_votes WHERE game_poll_id = ?",
        (game_poll_id,),
    )
    return _decode_votes(rows)
