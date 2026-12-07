"""Действия над постом в отложке: удалить, перегенерировать (синхронные, зовутся через to_thread)."""

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import ROOT, GroupConfig, Settings
from app.db import get_post_by_vk, init_db, set_post_status
from app.pipeline.models import Post
from app.vk.client import MIN_LEAD, VKClient
from app.vk.slots import free_slots

log = logging.getLogger(__name__)


def delete_scheduled(group: GroupConfig, vk_post_id: int, vk: VKClient, settings: Settings) -> None:
    if not group.id:
        raise RuntimeError(f"у группы {group.key} не указан id в config/groups.yaml")
    vk.delete_post(abs(group.id), vk_post_id)
    db = ROOT / settings.paths.db
    init_db(db)
    set_post_status(db, group.key, vk_post_id, "deleted")


def regenerate(group: GroupConfig, vk_post_id: int, vk: VKClient, settings: Settings, *,
               llm=None, images=None, text_checker=None, now: datetime | None = None) -> Post:
    """Собирает новый пост группы на слот старого, затем удаляет старый и ставит новый в отложку.

    Сначала сборка (2–3 мин), потом удаление: если сборка упала, старый пост остаётся на месте."""
    from app.images.factory import get_images
    from app.llm.factory import get_llm
    from app.pipeline.run import build_post, publish, save_draft

    if not group.id:
        raise RuntimeError(f"у группы {group.key} не указан id в config/groups.yaml")
    now = now or datetime.now(UTC)
    db = ROOT / settings.paths.db
    init_db(db)
    old = get_post_by_vk(db, group.key, vk_post_id)
    slot = None
    if old and old["publish_date"]:
        slot = datetime.fromtimestamp(old["publish_date"], tz=UTC)
        if slot < now + MIN_LEAD:
            slot = None
    if slot is None:
        slots = free_slots(group, [], settings.schedule.timezone, 48, now=now)
        slot = slots[0] if slots else None
    day = now.astimezone(ZoneInfo(settings.schedule.timezone)).strftime("%Y-%m-%d")
    out_dir = ROOT / settings.paths.out / day / f"{group.key}-regen-{now:%H%M%S}"
    post = build_post(group, llm=llm or get_llm(group, settings),
                      images=images or get_images(settings.images), settings=settings, db=db,
                      out_dir=out_dir, now=now, text_checker=text_checker)
    post.publish_date = slot
    vk.delete_post(abs(group.id), vk_post_id)
    set_post_status(db, group.key, vk_post_id, "replaced")
    publish(post, group, settings)
    save_draft(post, out_dir)
    return post


def upcoming(vk: VKClient, group: GroupConfig, hours: int = 24, now: datetime | None = None) -> list[dict]:
    """Записи из отложки группы на ближайшие `hours` часов."""
    now = now or datetime.now(UTC)
    end = (now + timedelta(hours=hours)).timestamp()
    return sorted((i for i in vk.list_scheduled(abs(group.id)) if i.get("date", 0) <= end),
                  key=lambda i: i.get("date", 0))
