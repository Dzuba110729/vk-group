"""Банк тем для юмора (config/humor_topics.yaml) с выбором без повторов за ~30 дней."""

import random
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel

from app.config import CONFIG_DIR
from app.db import all_topic_last_used, mark_topic_used, used_topic_ids

TOPICS_PATH = CONFIG_DIR / "humor_topics.yaml"


class Topic(BaseModel):
    id: str
    title: str
    format: str = ""


class HumorFormat(BaseModel):
    id: str
    name: str
    skeleton: str = ""
    example: str = ""


def load_formats(path: Path | str | None = None) -> list[HumorFormat]:
    data = yaml.safe_load(Path(path or TOPICS_PATH).read_text(encoding="utf-8")) or {}
    return [HumorFormat.model_validate(f) for f in data.get("formats", [])]


def load_topics(path: Path | str | None = None) -> list[Topic]:
    data = yaml.safe_load(Path(path or TOPICS_PATH).read_text(encoding="utf-8")) or {}
    topics = [Topic.model_validate(t) for t in data.get("topics", [])]
    ids = [t.id for t in topics]
    if len(ids) != len(set(ids)):
        raise ValueError("повторяющиеся id в humor_topics.yaml")
    return topics


def pick_topic(
    db_path: Path | str,
    group_key: str = "humor",
    days: int = 30,
    rng: random.Random | None = None,
    topics: list[Topic] | None = None,
    mark: bool = True,
) -> Topic:
    """Случайная тема, не использованная за `days` дней. Если все исчерпаны — самая давняя."""
    topics = topics or load_topics()
    rng = rng or random.Random()
    recent = used_topic_ids(db_path, group_key, days)
    free = [t for t in topics if t.id not in recent]
    if free:
        chosen = rng.choice(free)
    else:
        last = all_topic_last_used(db_path, group_key)
        chosen = min(topics, key=lambda t: (last.get(t.id, ""), rng.random()))
    if mark:
        mark_topic_used(db_path, group_key, chosen.id)
    return chosen


def weekday_hint(now: datetime) -> str:
    """Мягкая подсказка по дню недели (для выбора формата шутки)."""
    return {0: "понедельник", 4: "пятница", 5: "суббота", 6: "воскресенье"}.get(now.weekday(), "")
