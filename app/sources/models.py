"""Общий тип элемента-источника."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class SourceItem(BaseModel):
    group_key: str
    kind: Literal["news", "joke", "card"] = "news"
    title: str
    summary: str = ""
    url: str = ""
    published_at: datetime | None = None
    image_url: str | None = None
    raw_text: str = ""
    feed: str = ""  # URL ленты, из которой пришёл элемент
