"""Фильтр новых элементов: по URL и по похожести заголовков (за ~14 дней и внутри выборки)."""

from pathlib import Path

from rapidfuzz import fuzz

from app.db import recent_posts, save_post
from app.sources.models import SourceItem

THRESHOLD = 85


def _norm_url(url: str) -> str:
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()


def similar_titles(a: str, b: str, threshold: int = THRESHOLD) -> bool:
    """Похожи ли заголовки. token_set_ratio учитываем только для достаточно длинных заголовков,
    иначе короткий заголовок «входит» в любой длинный и даёт ложные срабатывания."""
    a, b = a.lower(), b.lower()
    if fuzz.token_sort_ratio(a, b) >= threshold:
        return True
    return min(len(a.split()), len(b.split())) >= 4 and fuzz.token_set_ratio(a, b) >= threshold


def filter_new(
    db_path: Path | str | None,
    items: list[SourceItem],
    days: int = 14,
    threshold: int = THRESHOLD,
) -> list[SourceItem]:
    """Оставляет только новые элементы. Порядок сохраняется; db_path=None — только внутри выборки."""
    known_urls: set[str] = set()
    known_titles: dict[str, list[str]] = {}
    if db_path is not None and items:
        for gk in {i.group_key for i in items}:
            known_titles.setdefault(gk, [])
            for url, _ in recent_posts(db_path, gk, days=None):
                if url:
                    known_urls.add(f"{gk}|{_norm_url(url)}")
            for _, title in recent_posts(db_path, gk, days):
                known_titles.setdefault(gk, []).append(title)
    out: list[SourceItem] = []
    seen_titles: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for it in items:
        key = f"{it.group_key}|{_norm_url(it.url)}"
        if it.url and (key in known_urls or key in seen_urls):
            continue
        if any(similar_titles(it.title, t, threshold) for t in known_titles.get(it.group_key, [])):
            continue
        if any(g == it.group_key and similar_titles(it.title, t, threshold) for g, t in seen_titles):
            continue
        seen_urls.add(key)
        seen_titles.append((it.group_key, it.title))
        out.append(it)
    return out


def mark_used(db_path: Path | str, item: SourceItem, vk_post_id: int | None = None,
              publish_date: int | None = None, status: str = "scheduled") -> None:
    """Отмечает элемент использованным (запись в posts). Повторный вызов безопасен."""
    import sqlite3

    try:
        save_post(db_path, item.group_key, item.title, item.url or None, vk_post_id, publish_date,
                  status=status)
    except sqlite3.IntegrityError:
        pass
