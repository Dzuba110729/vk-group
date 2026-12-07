"""Локальный пакет материалов для последующей передачи LidFly; сетевых вызовов нет."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from app.config import GroupConfig
from app.pipeline.models import Post


def export_posts(results: list[tuple[str, Post | Exception]], groups: list[GroupConfig],
                 directory: Path) -> Path:
    ids = {g.key: abs(g.id) for g in groups}
    entries = []
    for _, post in results:
        if not isinstance(post, Post) or post.status not in ("ready", "draft"):
            continue
        image = Path(post.image_path).resolve() if post.image_path else None
        entries.append({
            "content_id": hashlib.sha256(f"{post.group}\n{post.text}".encode()).hexdigest(),
            "group_key": post.group, "vk_group_id": ids[post.group],
            "text": post.text, "image_path": str(image) if image else None,
            "image_sha256": hashlib.sha256(image.read_bytes()).hexdigest() if image else None,
            "publish_at": post.publish_date.isoformat() if post.publish_date else None,
            "source_url": post.source_url, "status": post.status,
        })
    payload = {"format": "vk-group-content-v1", "destination": "lidfly",
               "published": False, "created_at": datetime.now(UTC).isoformat(),
               "note": "Локальный пакет, не официальный формат импорта LidFly. "
                       "Загрузка и публикация требуют отдельного подключения.",
               "posts": entries}
    target = directory / "lidfly-content.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target
