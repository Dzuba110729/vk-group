"""Локальный резерв ранее прочитанных источников на случай пустых RSS."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from app.sources.models import SourceItem

log = logging.getLogger(__name__)


def merge_sources(path: Path, items: list[SourceItem]) -> list[SourceItem]:
    saved = []
    if path.exists():
        try:
            saved = [SourceItem.model_validate(item) for item in json.loads(path.read_text())]
        except (OSError, ValueError, TypeError):
            log.warning("Не удалось прочитать резерв источников %s", path)
    by_url = {item.url: item for item in [*saved, *items] if item.url}
    merged = sorted(by_url.values(), key=lambda i: i.published_at or
                    datetime.min.replace(tzinfo=UTC), reverse=True)[:2000]
    if items:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps([i.model_dump(mode="json") for i in merged],
                                             ensure_ascii=False))
            temporary.replace(path)
        except OSError:
            log.exception("Не удалось сохранить резерв источников %s", path)
    return merged
