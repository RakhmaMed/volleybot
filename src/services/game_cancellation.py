"""Возвраты за закрытые игры по исходным списаниям, без изменения кассы."""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from sqlite3 import Row

from ..db import get_cancellation_charges, get_regular_games_for_date
from ..db2 import DB
from ..types import GameRefund
from ..utils import count_games_in_month


@dataclass(frozen=True)
class CancellationPlan:
    game_date: str
    hall_id: int | None
    games: tuple[tuple[str, str], ...]
    refunds: tuple[GameRefund, ...]
    manual_count: int
    legacy_count: int

    def summary(self) -> str:
        singles = [r for r in self.refunds if r.subscription_id is None]
        subs = [r for r in self.refunds if r.subscription_id is not None]
        lines = [
            f"📅 {self.game_date} (МСК): {', '.join(name for _, name in self.games)}",
            f"Разовые: {len(singles)} на {sum(r.amount for r in singles)} ₽",
            f"Абонементы: {len(subs)} на {sum(r.amount for r in subs)} ₽ (включая не записавшихся на игру)",
            f"Всего на балансы: {sum(r.amount for r in self.refunds)} ₽. Касса не изменится.",
        ]
        if self.legacy_count:
            lines.append(
                f"⚠️ Старые абонементы ({self.legacy_count}): доля по числу таких дней недели в месяце."
            )
        if self.manual_count:
            lines.append(
                f"⚠️ Не подтверждено списаний за абонемент: {self.manual_count}. Проверьте вручную — эти суммы не включены."
            )
        return "\n".join(lines)


def _subscription_share(
    charge: Row, game_date: str, hall_id: int | None, name: str
) -> tuple[int, int] | None:
    """Доля зала в фактической цене комбо и исходное число оплаченных игр."""
    if charge["subscription_json"]:
        halls = json.loads(charge["subscription_json"])
        key = str(hall_id)
        if key not in halls or game_date in halls[key]["excluded"]:
            return None
        games = halls[key]["games"]
        index = list(halls).index(key)
    else:
        # До сохранения разбивки бот писал «Абонемент: Зал 1, Зал 2 (YYYY-MM)».
        names = (
            charge["description"]
            .removeprefix("Абонемент: ")
            .removesuffix(f" ({game_date[:7]})")
        )
        halls = [name] if names == name else names.split(", ")
        if name not in halls:
            return None
        index = halls.index(name)
        weekday = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[
            date.fromisoformat(game_date).weekday()
        ]
        games = count_games_in_month(weekday, game_date[:7])
    price, remainder = divmod(charge["paid"], len(halls))
    return price + int(index < remainder), games


def plan_cancellation(
    db: DB, game_date: str, hall_id: int | None
) -> CancellationPlan | None:
    games = []
    refunds = []
    legacy = manual = 0
    for game in get_regular_games_for_date(db, game_date, hall_id):
        if game["status"] != "closed":
            continue
        poll_id = game["poll_id"]
        name = game["poll_name_snapshot"]
        template_id = game["poll_template_id"]
        games.append((poll_id, name))
        participants, charges = get_cancellation_charges(
            db, poll_id, template_id, game_date[:7]
        )
        singles = set()
        subscribers = set()
        for player in participants:
            uid = player["player_id"]
            if (
                player["charge_source"] == "single_game"
                and player["charged_amount"] > 0
            ):
                refunds.append(GameRefund(poll_id, uid, player["charged_amount"]))
                singles.add(uid)
            elif player["is_subscriber"] or player["charge_source"] == "subscription":
                subscribers.add(uid)

        # Абонемент оплачен за весь зал, даже если игрок не записывался на эту дату.
        candidates = defaultdict(list)
        for charge in charges:
            share = _subscription_share(charge, game_date, template_id, name)
            if share is not None and charge["player_id"] not in singles:
                candidates[charge["player_id"]].append((charge, *share))
        manual += len(subscribers.difference(candidates))
        for uid, matches in candidates.items():
            if len(matches) != 1:
                manual += 1
                continue
            charge, price, count = matches[0]
            cancelled = charge["previous_games"] + 1
            if cancelled > count:
                manual += 1
                continue
            # Округляем суммарный возврат, чтобы за все игры вернуть ровно цену зала.
            amount = (price * cancelled + count // 2) // count - charge["returned"]
            if amount > 0:
                refunds.append(
                    GameRefund(poll_id, uid, amount, charge["id"], charge["returned"])
                )
                legacy += int(not charge["subscription_json"])
    if not games:
        return None
    return CancellationPlan(
        game_date, hall_id, tuple(sorted(games)), tuple(refunds), manual, legacy
    )
