"""Результат сборки поста."""

from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


class Post(BaseModel):
    group: str
    text: str
    image_path: Path | None = None
    source_url: str = ""
    publish_date: datetime | None = None
    status: str = "draft"  # draft | scheduled
    meta: dict[str, Any] = Field(default_factory=dict)


class PostRejected(Exception):
    """Пост не прошёл самопроверку или тема не подходит."""


class NothingToPost(Exception):
    """Нет подходящих кандидатов (источники пусты, всё дубли и т.п.)."""
