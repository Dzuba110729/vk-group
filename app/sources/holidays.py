"""Календарь праздников и ежедневные рубрики для открыток (config/holidays.json)."""

import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel

from app.config import CONFIG_DIR

DEFAULT_PATH = CONFIG_DIR / "holidays.json"


class Occasion(BaseModel):
    date: date
    name: str
    kind: str  # holiday | rubric
    hint: str = ""
    part: str = ""  # для рубрик: morning | evening
    sensitive: str | None = None
    id: str = ""


def orthodox_easter(year: int) -> date:
    """Православная Пасха (алгоритм Мееуса, юлианский календарь + 13 дней, верно для 1900–2099)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def resolve_rule(rule: dict, year: int) -> date:
    t = rule["type"]
    if t == "fixed":
        return date(year, rule["month"], rule["day"])
    if t == "nth_weekday":
        return _nth_weekday(year, rule["month"], rule["weekday"], rule["n"])
    if t == "day_of_year":
        return date(year, 1, 1) + timedelta(days=rule["n"] - 1)
    if t == "easter":
        return orthodox_easter(year) + timedelta(days=rule["offset"])
    raise ValueError(f"неизвестный тип правила: {t}")


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_calendar(path: Path | str | None = None) -> dict:
    return _load(str(path or DEFAULT_PATH))


def holidays_between(
    start: date,
    end: date,
    include_sensitive: bool = False,
    path: Path | str | None = None,
) -> list[Occasion]:
    """Праздники в [start, end] включительно. «Чувствительные» (религия/война) — по флагу."""
    cal = load_calendar(path)
    out: list[Occasion] = []
    for h in cal["holidays"]:
        if h.get("sensitive") and not include_sensitive:
            continue
        for year in range(start.year, end.year + 1):
            d = resolve_rule(h["rule"], year)
            if start <= d <= end:
                out.append(
                    Occasion(date=d, name=h["name"], kind="holiday", hint=h.get("hint", ""),
                             sensitive=h.get("sensitive"))
                )
    return sorted(out, key=lambda o: o.date)


def rubrics_for(day: date, path: Path | str | None = None) -> list[Occasion]:
    cal = load_calendar(path)
    return [
        Occasion(date=day, name=r["name"], kind="rubric", hint=r.get("hint", ""),
                 part=r.get("part", ""), id=r["id"])
        for r in cal.get("rubrics", [])
        if day.weekday() in r["weekdays"]
    ]


def upcoming(
    start: date | None = None,
    days: int = 7,
    include_sensitive: bool = False,
    with_rubrics: bool = True,
    path: Path | str | None = None,
) -> list[Occasion]:
    """Праздники (и опционально ежедневные рубрики) на `days` дней начиная со `start`
    (включая сам день). Внутри дня: праздники раньше рубрик."""
    start = start or date.today()
    end = start + timedelta(days=days - 1)
    out = holidays_between(start, end, include_sensitive, path)
    if with_rubrics:
        for i in range(days):
            out.extend(rubrics_for(start + timedelta(days=i), path))
    return sorted(out, key=lambda o: (o.date, o.kind != "holiday"))
