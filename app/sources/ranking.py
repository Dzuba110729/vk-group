"""Отбор кандидатов: свежесть + ключевые слова группы. ИИ-выбор лучшей — этап 7."""

import math
from datetime import UTC, datetime

from app.config import GroupConfig
from app.sources.models import SourceItem

HALF_LIFE_H = 12.0
MAX_AGE_H = 72.0


def score_item(item: SourceItem, keywords: list[str], now: datetime) -> float:
    if item.published_at:
        age_h = max((now - item.published_at).total_seconds() / 3600, 0.0)
        fresh = 10 * math.exp(-math.log(2) * age_h / HALF_LIFE_H)
    else:
        fresh = 1.0  # дата неизвестна — слегка выше «старых», ниже «свежих»
    title, body = item.title.lower(), f"{item.summary} {item.raw_text[:1500]}".lower()
    kw = 0.0
    for k in keywords:
        k = k.lower()
        if k in title:
            kw += 3
        elif k in body:
            kw += 1
    bonus = (1.0 if item.image_url else 0.0) + (1.0 if len(item.summary) >= 120 else 0.0)
    return fresh + min(kw, 12) + bonus


def top_candidates(
    items: list[SourceItem],
    group: GroupConfig,
    n: int = 8,
    now: datetime | None = None,
    max_age_h: float | None = MAX_AGE_H,
    per_feed: int | None = None,
) -> list[SourceItem]:
    """Топ-N по скорингу. Слишком старые отбрасываются; `per_feed` ограничивает долю одной ленты."""
    now = now or datetime.now(UTC)
    fresh = [
        i for i in items
        if max_age_h is None or i.published_at is None
        or (now - i.published_at).total_seconds() / 3600 <= max_age_h
    ]
    ranked = sorted(fresh, key=lambda i: score_item(i, group.keywords, now), reverse=True)
    if per_feed is None:
        per_feed = max(2, math.ceil(n / 2))
    out: list[SourceItem] = []
    count: dict[str, int] = {}
    for it in ranked:
        if count.get(it.feed, 0) >= per_feed:
            continue
        count[it.feed] = count.get(it.feed, 0) + 1
        out.append(it)
        if len(out) == n:
            break
    return out
