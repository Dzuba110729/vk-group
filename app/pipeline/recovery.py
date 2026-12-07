"""Возобновляемый ежедневный прогон. Вызывать под общим plan-day lock."""

import json
import logging
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.config import ROOT
from app.db import init_db, planned_dates
from app.pipeline.models import NothingToPost, Post
from app.vk.slots import free_slots

log = logging.getLogger(__name__)


def plan_scheduled(*, groups, settings, now=None, images=None, llm_factory=None,
                   text_checker=None, out_root=None, collector=None):
    from app.images.factory import get_images
    from app.llm.factory import get_llm
    from app.pipeline.run import build_post, publish, save_draft
    from app.vk.lidfly_publisher import LidFlyPublisher

    fixed_now = now
    now = now or datetime.now(UTC)
    zone = ZoneInfo(settings.schedule.timezone)
    day = now.astimezone(zone).date()
    start = datetime.combine(day, time.min, zone)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    folder = (out_root or ROOT / settings.paths.out) / str(day) / "scheduled"
    db = ROOT / settings.paths.db
    init_db(db)
    publisher = LidFlyPublisher()
    results = []
    for group in sorted((g for g in groups if g.enabled), key=lambda g: min(g.slots)):
        directory = folder / group.key
        directory.mkdir(parents=True, exist_ok=True)
        saved = directory / "post.json"
        try:
            post = Post.model_validate_json(saved.read_text()) if saved.exists() else None
            if post is not None and post.status == "scheduled":
                results.append((group.key, post))
                continue
            if post is None:
                # Существующие слоты, включая уже опубликованные, не переносим.
                busy = [d for d in planned_dates(db, group.key, scheduled_only=True)
                        if start.timestamp() <= d <= end.timestamp()]
                if busy:
                    results.append((group.key, Post(group=group.key, text="", status="scheduled",
                        publish_date=datetime.fromtimestamp(busy[0], zone), meta={"already_present": True})))
                    continue
                live = publisher.list_day(abs(group.id), start, end)
                if live:
                    p = live[0]
                    results.append((group.key, Post(group=group.key, text=p.get("text", ""), status="scheduled",
                        publish_date=datetime.fromtimestamp(p["date"], zone),
                        meta={"vk_post_id": p.get("post_id", p.get("id")), "already_present": True})))
                    continue
                # Старый процесс мог погибнуть после wall.post, не сохранив Post.
                # Не создаём новый текст/ключ поверх неопределённой операции.
                for journal in (ROOT / "data/lidfly-operations").glob("*.json"):
                    if journal.name.endswith("-result.json"):
                        continue
                    args = json.loads(journal.read_text())
                    if (args.get("connection_id") == settings.lidfly_connection_id
                            and args.get("group_id") == abs(group.id)
                            and start.timestamp() <= args.get("publish_date", 0) <= end.timestamp()):
                        raise RuntimeError("Найдена незавершённая операция LidFly; ожидает сверки, новая запись заблокирована")
                images = images or get_images(settings.images)
                llm_factory = llm_factory or (lambda g: get_llm(g, settings))
                post = build_post(group, llm=llm_factory(group), images=images, settings=settings,
                    db=db, out_dir=directory, now=fixed_now or datetime.now(UTC), occasion_day=day,
                    text_checker=text_checker, collector=collector, resume=True)
                current = fixed_now or datetime.now(UTC)
                slots = [s for s in free_slots(group, [], settings.schedule.timezone, 24, now=current)
                         if s.date() == day]
                # Если сеть восстановилась после слота, новый пост догоняет сегодня.
                # Это ещё не созданная запись; уже отложенные никогда не меняем.
                post.publish_date = slots[0] if slots else (current + timedelta(minutes=10)).astimezone(zone)
                if post.publish_date.date() != day:
                    raise RuntimeError("Сегодня не осталось времени для безопасной постановки")
                save_draft(post, directory)  # обязательно ДО сетевого запроса
            current = fixed_now or datetime.now(UTC)
            if post.publish_date < current + timedelta(minutes=5):
                sent = False
                for journal in (ROOT / "data/lidfly-operations").glob("*.json"):
                    if journal.name.endswith("-result.json"):
                        continue
                    args = json.loads(journal.read_text())
                    if (args.get("connection_id") == settings.lidfly_connection_id
                            and args.get("group_id") == abs(group.id)
                            and args.get("message") == post.text
                            and args.get("publish_date") == int(post.publish_date.timestamp())):
                        sent = True
                        break
                if not sent:
                    replacement = (current + timedelta(minutes=10)).astimezone(zone)
                    if replacement.date() != day:
                        raise RuntimeError("Нет времени для безопасного повтора сегодня")
                    post.publish_date = replacement
                    save_draft(post, directory)
            publish(post, group, settings, publisher)
            save_draft(post, directory)
            results.append((group.key, post))
        except Exception as error:
            if isinstance(error, NothingToPost):
                log.info("%s: ожидание источника/фото, повтор через 10 минут: %s", group.key, error)
            else:
                log.exception("%s: ежедневная задача сохранена, повтор через 10 минут", group.key)
            results.append((group.key, error))
    return results
