"""Полные шаблоны для тестов, подменяющих чтение из БД."""

from src.types import PlayerId, PollTemplate, PollTemplateId


def make_poll_template(
    name: str,
    poll_id: PollTemplateId = 1,
    *,
    cost: int = 150,
    cost_per_game: int = 0,
    enabled: int = 1,
    game_day: str = "tue",
    game_hour_utc: int = 18,
    game_minute_utc: int = 0,
    open_day: str = "mon",
    place: str | None = None,
    subs: tuple[PlayerId, ...] = (),
) -> PollTemplate:
    return PollTemplate(
        id=poll_id,
        name=name,
        place=place,
        message=f"Игра {name}",
        open_day=open_day,
        open_hour_utc=10,
        open_minute_utc=0,
        game_day=game_day,
        game_hour_utc=game_hour_utc,
        game_minute_utc=game_minute_utc,
        cost=cost,
        cost_per_game=cost_per_game,
        enabled=enabled,
        created_at="2026-01-01 00:00:00",
        updated_at="2026-01-01 00:00:00",
        subs=list(subs),
    )
