"""Распределение слотов публикации: ближайшие свободные времена из groups.yaml."""

import random
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import GroupConfig
from app.vk.client import MIN_LEAD

JITTER_MIN = 10  # ±минут
BUSY_TOLERANCE = timedelta(minutes=20)  # занятым считаем слот, если рядом уже есть запись


def _to_dt(x: datetime | float) -> datetime:
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=UTC)
    return datetime.fromtimestamp(x, tz=UTC)


def free_slots(
    group: GroupConfig,
    busy: Iterable[datetime | int | float],
    tz: str,
    hours_ahead: int,
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> list[datetime]:
    """Свободные publish_date (aware, в часовом поясе tz) на hours_ahead часов вперёд.

    busy — уже занятые времена (datetime или unix-секунды из list_scheduled()['date']).
    """
    rng = rng or random.Random()
    zone = ZoneInfo(tz)
    now = (now or datetime.now(UTC)).astimezone(zone)
    start, end = now + MIN_LEAD, now + timedelta(hours=hours_ahead)
    busy_dt = [_to_dt(b) for b in busy]

    result: list[datetime] = []
    day = now.date() - timedelta(days=1)
    while day <= end.date():
        for s in group.slots:
            hh, mm = map(int, s.split(":"))
            nominal = datetime(day.year, day.month, day.day, hh, mm, tzinfo=zone)
            if not (start <= nominal <= end):
                continue
            if any(abs(b - nominal) <= BUSY_TOLERANCE for b in busy_dt):
                continue
            slot = nominal + timedelta(minutes=rng.randint(-JITTER_MIN, JITTER_MIN))
            if slot >= start:
                result.append(slot)
        day += timedelta(days=1)
    return sorted(result)
