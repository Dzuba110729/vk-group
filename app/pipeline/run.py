"""Сборка поста для группы: sources → write → image → check; plan_day по всем группам."""

import logging
import random
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import ROOT, GroupConfig, Settings, load_groups, load_settings
from app.db import init_db, mark_topic_used, planned_dates
from app.images import overlay, photo
from app.images.art_direction import choose_art_direction
from app.images.base import ImageProvider
from app.images.mflux_local import build_prompt, generate_with_text_check
from app.llm.base import LLMProvider
from app.llm.schemas import check_post, write_post
from app.pipeline.brands import abstract_scene
from app.pipeline.guard import banned_topic
from app.pipeline.models import NothingToPost, Post, PostRejected
from app.sources import holidays, ideas, rss
from app.sources.archive import merge_sources
from app.sources.dedup import filter_new
from app.sources.models import SourceItem
from app.sources.ranking import MAX_AGE_H, top_candidates
from app.vk.publisher import Publisher
from app.vk.slots import free_slots

log = logging.getLogger(__name__)

MAX_NEWS_CHARS = 900  # лимит из CLAUDE.md для поля text новости
WRITE_RETRIES = 2  # повторов write_post после неудачной самопроверки
PICK_SCHEMA = {
    "type": "object",
    "properties": {"index": {"type": "integer"}, "reason": {"type": "string"}},
    "required": ["index", "reason"],
    "additionalProperties": False,
}
TextChecker = Callable[[Path], bool]


def pick_best(items: list[SourceItem], group: GroupConfig, llm: LLMProvider) -> SourceItem:
    """ИИ выбирает самую интересную новость; при сбое — первая по рейтингу."""
    if len(items) == 1:
        return items[0]
    lines = "\n".join(f"{i}. {it.title} — {it.summary[:200]}" for i, it in enumerate(items))
    prompt = (
        f"Группа ВК «{group.title}» ({group.topic}). Выбери ОДНУ самую интересную и безопасную для "
        f"аудитории новость (без политики, войны, религии). Верни index.\n\n{lines}"
    )
    try:
        idx = int(llm.generate_json(prompt, PICK_SCHEMA)["index"])
        if not 0 <= idx < len(items):
            raise ValueError("индекс новости вне списка")
        return items[idx]
    except Exception as e:  # noqa: BLE001
        log.warning("%s: выбор новости ИИ не удался (%s), беру первую", group.key, e)
        return items[0]


def _compose_text(draft: dict[str, Any], with_title: bool = True, photo_credit: str = "") -> str:
    text = draft["text"].strip()
    title = draft.get("title", "").strip()
    if with_title and title and not text.startswith(title):
        text = f"{title}\n\n{text}"
    tags = [t if t.startswith("#") else f"#{t}" for t in draft.get("hashtags", []) if t.strip()]
    missing = [t for t in tags if t.lower() not in text.lower()]
    if missing:
        text += "\n\n" + " ".join(missing)
    url = draft.get("source_url", "")
    if url and url not in text:
        text += f"\n\nИсточник: {url}"
    if photo_credit:
        text += f"\n{photo_credit}"
    return text


def write_checked(group: GroupConfig, item: dict[str, Any] | None, llm: LLMProvider,
                  illustration: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """write_post + check_post; до WRITE_RETRIES перегенераций с замечаниями."""
    feedback: list[str] = []
    last: dict[str, Any] = {}
    for attempt in range(WRITE_RETRIES + 1):
        draft = write_post(group, item, llm=llm, feedback=feedback or None, illustration=illustration)
        bad = banned_topic(draft.get("title", ""), draft.get("text", ""))
        n = len(draft.get("text", ""))
        if bad:
            last = {"ok": False, "issues": [f"запрещённая тема: «{bad}»"]}
        elif group.kind == "cards" and item and item.get("avoid_morning") and re.search(
                r"добр\w*\s+утр\w*", " ".join(str(draft.get(k, ""))
                for k in ("title", "text", "overlay_text")), re.IGNORECASE):
            last = {"ok": False, "issues": [
                "Выбрана другая рубрика: убери пожелание доброго утра из текста и надписи."]}
        elif group.kind == "news" and n > MAX_NEWS_CHARS:
            last = {"ok": False, "issues": [
                f"текст {n} символов — сократи до {MAX_NEWS_CHARS - 50} (лимит {MAX_NEWS_CHARS})"]}
        else:
            last = check_post(draft, item, llm=llm, kind=group.kind,
                              editorial_rules=group.editorial_rules)
        if last["ok"]:
            return draft, {"attempts": attempt + 1, **last}
        feedback = list(last["issues"])
        log.warning("%s: проверка не пройдена (%s), попытка %d", group.key, feedback, attempt + 1)
    raise PostRejected(f"{group.key}: не прошёл самопроверку: {last['issues']}")


def _source_dict(item: SourceItem, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    return {"title": item.title, "summary": (item.raw_text or item.summary)[:2000], "url": item.url,
            "published_at": item.published_at.isoformat() if item.published_at else "неизвестна",
            "archival": item.published_at is None or
                        (now - item.published_at).total_seconds() > MAX_AGE_H * 3600}


def collect_ranked(group: GroupConfig, db: Path, llm: LLMProvider, now: datetime,
                   stage_items: Callable[[GroupConfig], list[SourceItem]] | None = None,
                   skip_urls: frozenset[str] = frozenset()) -> list[SourceItem]:
    """Кандидаты по убыванию интереса: выбор ИИ первым, остальные по рейтингу."""
    items = (stage_items or rss.collect_group)(group)
    if stage_items is None:
        items = merge_sources(db.parent / "source-cache" / f"{group.key}.json", items)
    new = [i for i in filter_new(db if db.exists() else None, items) if i.url not in skip_urls]
    safe = [i for i in new if not banned_topic(i.title, i.summary)]
    if group.require_keywords:
        safe = [i for i in safe if any(k.lower() in f"{i.title} {i.summary} {i.raw_text}".lower()
                                      for k in group.keywords)]
    fresh = [i for i in safe if i.published_at is not None
             and (now - i.published_at).total_seconds() <= MAX_AGE_H * 3600]
    fresh_urls = {i.url for i in fresh}
    reserve = [i for i in safe if i.url not in fresh_urls] if group.allow_older_sources else []
    top = top_candidates(fresh, group, n=8, now=now)
    older = top_candidates(reserve, group, n=8, now=now, max_age_h=None)
    if not top and not older:
        raise NothingToPost(f"{group.key}: нет подходящих неиспользованных источников "
                            f"(собрано {len(items)}, новых {len(new)}, безопасных {len(safe)})")
    preferred = top or older
    best = pick_best(preferred, group, llm)
    return [best] + [i for i in preferred if i is not best] + (older if top else [])


def collect_news(group: GroupConfig, db: Path, llm: LLMProvider, now: datetime,
                 stage_items: Callable[[GroupConfig], list[SourceItem]] | None = None) -> SourceItem:
    best = collect_ranked(group, db, llm, now, stage_items)[0]
    if group.use_source_photo and not best.image_url:
        rss.enrich_images([best])
    return best


def _photo_urls(item: SourceItem) -> Iterator[str]:
    """Фото-кандидаты: image_url из RSS, затем (лениво) og:image статьи — обычно крупнее превью."""
    if item.image_url:
        yield item.image_url
    if item.url:
        with rss.make_client() as client:
            og = rss.fetch_og_image(item.url, client)
        if og and og != item.image_url:
            yield og


def find_source_photo(group: GroupConfig, ranked: list[SourceItem], raw: Path,
                      ) -> tuple[SourceItem, str | None, list[str]]:
    """Берёт первую из лучших новостей, у которой нашлось подходящее фото.

    Возвращает (новость, url фото или None, причины отказов). Если фото нет ни у кого —
    лучшая новость и None; решение (пропуск или кадр без машин) принимает build_post."""
    rejects: list[str] = []
    for item in ranked[:group.photo_tries]:
        for url in _photo_urls(item):
            try:
                photo.fetch_source_photo(url, raw, group.photo_min_side)
                return item, url, rejects
            except Exception as e:  # noqa: BLE001
                rejects.append(f"{url}: {e}")
                log.info("%s: фото не подошло (%s)", group.key, rejects[-1])
    return ranked[0], None, rejects


def humor_idea(db: Path, now: datetime, rng: random.Random | None = None,
               mark: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    t = ideas.pick_topic(db, "humor", rng=rng, mark=mark)
    hint = ideas.weekday_hint(now)
    idea = f"{t.title}. Формат: {t.format}." + (f" Сегодня {hint}." if hint else "")
    return {"idea": idea}, {"topic_id": t.id, "topic": t.title}


def card_idea(day: date, hour_part: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Праздник дня или календарное чередование рубрик, стабильное при повторе."""
    occ = holidays.upcoming(day, 1)
    holiday = [o for o in occ if o.kind == "holiday"]
    rubrics = [o for o in occ if o.kind == "rubric"]
    part = hour_part or "morning"
    rubrics = [o for o in rubrics if not o.part or o.part == part]
    rotation = holidays.load_calendar().get("daily_rotation", [])
    if rotation and part != "evening":
        wanted = rotation[day.toordinal() % len(rotation)]
        rubrics.sort(key=lambda o: o.id != wanted)
    o = (holiday or rubrics or [None])[0]
    if o is None:
        return {"idea": "Просто тёплое пожелание хорошего дня"}, {"occasion": "generic"}
    season = ("зима", "весна", "лето", "осень")[(day.month % 12) // 3]
    idea = f"{o.name}. {o.hint} Сезон: {season}.".strip()
    if o.kind == "rubric" and o.id != "good-morning":
        idea += " Не подменяй выбранную тему пожеланием доброго утра: ни в тексте, ни в надписи."
    return {"idea": idea, "avoid_morning": o.kind == "rubric" and o.id != "good-morning"}, {
        "occasion": o.name, "occasion_kind": o.kind, "occasion_id": o.id}


def make_image(group: GroupConfig, draft: dict[str, Any], out_dir: Path, images: ImageProvider,
               settings: Settings, text_checker: TextChecker | None = None,
               photo_url: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Картинка поста → out_dir/image.png. Фото источника (уже скачано в raw.png) или генерация.

    Для humor/cards накладывает надпись. При strip_brands из промпта вырезаются марки/модели."""
    meta: dict[str, Any] = {}
    raw = out_dir / "raw.png"
    caption = draft.get("overlay_text", "").strip() if group.kind != "news" else ""
    if photo_url:
        meta["image_source"] = photo_url
    else:
        image_prompt = draft["image_prompt"]
        if group.strip_brands:  # группа про машины: в кадре машин быть не должно (FLUX путает марки)
            image_prompt, replaced = abstract_scene(image_prompt)
            if replaced:
                meta["image_prompt_replaced"] = True
                log.warning("%s: в image_prompt были машины/марки — заменён на кадр без машин", group.key)
        prompt = build_prompt(group.image_style, image_prompt, caption=group.kind != "news")
        checker = text_checker if group.kind != "news" else None
        generate_with_text_check(images, prompt, raw, checker, settings.images.text_retries,
                                 strict=settings.images.provider == "codex")
        meta["image_provider"] = getattr(images, "name", settings.images.provider)
        meta["image_prompt_full"] = prompt
        meta["seed"] = getattr(images, "last_seed", None)
    final = overlay.compose(raw, out_dir / "image.png", caption=caption,
                            watermark=group.watermark, size=settings.images.final_size,
                            position="bottom", crop="image_source" not in meta)
    return final, meta


def build_post(group: GroupConfig, *, llm: LLMProvider, images: ImageProvider,
               settings: Settings | None = None, db: Path | None = None,
               out_dir: Path, now: datetime | None = None,
               text_checker: TextChecker | None = None,
               collector: Callable[[GroupConfig], list[SourceItem]] | None = None,
               rng: random.Random | None = None,
               occasion_day: date | None = None,
               resume: bool = False,
               skip_urls: frozenset[str] = frozenset()) -> Post:
    """Один пост для группы. Бросает NothingToPost / PostRejected / ImageError."""
    settings = settings or load_settings()
    db = db or ROOT / settings.paths.db
    now = now or datetime.now(UTC)
    out_dir.mkdir(parents=True, exist_ok=True)
    prepared = out_dir / "prepared.json"
    if resume and prepared.exists():
        post = Post.model_validate_json(prepared.read_text())
        if group.rotate_image_style and not post.meta.get("source_photo_url"):
            art = post.meta.setdefault("image_art_direction", choose_art_direction(group,
                occasion_day or now.astimezone(ZoneInfo(settings.schedule.timezone)).date()))
            group = group.model_copy(update={"image_style": art["prompt"]})
        path, extra = make_image(group, post.meta, out_dir, images, settings, text_checker,
                                 post.meta.get("source_photo_url"))
        post.image_path = path
        post.meta.update(extra)
        return post
    init_db(db)
    item: SourceItem | None = None
    src: dict[str, Any] | None
    meta: dict[str, Any] = {}
    if group.rotate_image_style and not group.use_source_photo:
        art = choose_art_direction(group,
            occasion_day or now.astimezone(ZoneInfo(settings.schedule.timezone)).date())
        meta["image_art_direction"] = art
        group = group.model_copy(update={"image_style": art["prompt"]})
    photo_url: str | None = None
    if group.kind == "news":
        ranked = collect_ranked(group, db, llm, now, collector, skip_urls)
        rejected = []
        photo_attempts = {False: 0, True: 0}
        draft = check = None
        for candidate in ranked:
            src = _source_dict(candidate, now)
            photo_url = None
            if group.use_source_photo:
                bucket = src["archival"]
                if photo_attempts[bucket] >= group.photo_tries:
                    continue
                photo_attempts[bucket] += 1
                _, photo_url, rejects = find_source_photo(group, [candidate], out_dir / "raw.png")
                meta.setdefault("photo_rejects", []).extend(rejects)
                if not photo_url and not group.allow_generated_image:
                    continue
            try:
                draft, check = write_checked(group, src, llm,
                    illustration=group.use_source_photo and not photo_url)
            except PostRejected as error:
                rejected.append(str(error))
                log.warning("%s: источник отклонён, пробую следующий: %s", group.key, error)
                continue
            item = candidate
            meta.update(source_title=item.title, source_published_at=src["published_at"],
                        source_archival=src["archival"])
            break
        if draft is None:
            if rejected:
                raise PostRejected(f"{group.key}: источники не прошли проверку: {rejected[-1]}")
            raise NothingToPost(f"{group.key}: нет подходящего фото в свежих и резервных "
                                f"источниках. Причины: {meta.get('photo_rejects')}")
    elif group.kind == "humor":
        src, extra = humor_idea(db, now, rng, mark=False)
        meta.update(extra)
    else:
        src, extra = card_idea(occasion_day or now.astimezone(ZoneInfo(settings.schedule.timezone)).date())
        meta.update(extra)

    if group.kind != "news":
        draft, check = write_checked(group, src, llm)
    meta.update(title=draft["title"], image_prompt=draft["image_prompt"],
                overlay_text=draft.get("overlay_text", ""), check=check)
    if "_candidates" in draft:
        meta.update(humor_candidates=draft["_candidates"], humor_judge=draft["_judge"],
                    humor_format=draft["_format"])
    source_url = (item.url if item else "") or draft.get("source_url", "")
    if item and source_url:
        draft = {**draft, "source_url": source_url}
    credit = group.photo_credit if photo_url else ""
    meta["source_photo_url"] = photo_url
    post = Post(group=group.key, text=_compose_text(draft, with_title=group.kind == "news",
                                                    photo_credit=credit),
                source_url=source_url, meta=meta)
    if item and meta.get("source_archival") and item.published_at:
        post.text += f"\nМатериал источника от {item.published_at:%d.%m.%Y}."
    temporary = prepared.with_suffix(".tmp")
    temporary.write_text(post.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(prepared)
    image_path, img_meta = make_image(group, post.meta, out_dir, images, settings, text_checker, photo_url)
    post.image_path = image_path
    post.meta.update(img_meta)
    return post


def save_draft(post: Post, out_dir: Path) -> Path:
    path = out_dir / "post.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(post.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def plan_day(*, dry_run: bool, group_key: str | None = None, hours: int = 24, count: int = 1,
             llm_factory: Callable[[GroupConfig], LLMProvider] | None = None,
             images: ImageProvider | None = None, text_checker: TextChecker | None = None,
             settings: Settings | None = None, out_root: Path | None = None,
             now: datetime | None = None, groups: list[GroupConfig] | None = None,
             collector: Callable[[GroupConfig], list[SourceItem]] | None = None,
             scheduled: bool = False,
             ) -> list[tuple[str, Post | Exception]]:
    """Собрать по одному посту на группу. Ошибка одной группы не валит остальные."""
    from app.images.factory import get_images
    from app.llm.factory import get_llm

    settings = settings or load_settings()
    groups = [g for g in (groups if groups is not None else load_groups()) if g.enabled]
    if group_key:
        groups = [g for g in groups if g.key == group_key]
        if not groups:
            raise ValueError(f"нет группы {group_key!r}")
    if scheduled and not dry_run and settings.publisher == "lidfly":
        from app.pipeline.recovery import plan_scheduled

        return plan_scheduled(groups=groups, settings=settings, now=now, images=images,
                              llm_factory=llm_factory, text_checker=text_checker,
                              out_root=out_root, collector=collector)
    fixed_now = now
    now = now or datetime.now(UTC)
    images = images or get_images(settings.images)
    llm_factory = llm_factory or (lambda g: get_llm(g, settings))
    out_root = out_root or ROOT / settings.paths.out
    day = now.astimezone(ZoneInfo(settings.schedule.timezone)).strftime("%Y-%m-%d")
    run_dir = out_root / day / f"{now:%H%M%S}-{uuid.uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    db = ROOT / settings.paths.db
    init_db(db)
    results: list[tuple[str, Post | Exception]] = []
    publisher: Publisher | None = None  # один на прогон: общие паузы, лимит и блокировка после проверки ВК
    runs = [(g, i) for g in groups for i in range(1, (min(count, len(g.slots))
            if settings.publisher == "lidfly" else count) + 1)]
    done_urls: dict[str, set[str]] = {}  # повторные посты группы не берут уже использованную новость
    busy_dates: dict[str, list[int | datetime]] = {}
    for g, i in runs:
        out_dir = run_dir / (g.key if i == 1 else f"{g.key}-{i}")
        try:
            if g.key not in busy_dates:
                busy_dates[g.key] = list(planned_dates(db, g.key))
                if not dry_run and settings.publisher != "export":
                    if publisher is None:
                        from app.vk.publisher import get_publisher
                        publisher = get_publisher(settings)
                    busy_dates[g.key].extend(p["date"] for p in publisher.list_scheduled(abs(g.id)))
            provisional = free_slots(g, busy_dates[g.key], settings.schedule.timezone, hours,
                                     now=fixed_now or datetime.now(UTC))
            if not provisional:
                raise NothingToPost(f"{g.key}: все слоты горизонта уже заполнены")
            post = build_post(g, llm=llm_factory(g), images=images, settings=settings,
                              out_dir=out_dir, now=fixed_now or datetime.now(UTC),
                              occasion_day=provisional[0].date(),
                              text_checker=text_checker,
                              collector=collector,
                              skip_urls=frozenset(done_urls.get(g.key, ())))
            if post.source_url:
                done_urls.setdefault(g.key, set()).add(post.source_url)
            slots = free_slots(g, busy_dates[g.key], settings.schedule.timezone, hours,
                               now=fixed_now or datetime.now(UTC))
            post.publish_date = slots[0] if slots else None
            if post.publish_date is None:
                raise NothingToPost(f"{g.key}: нет свободного слота в горизонте {hours} часов")
            busy_dates[g.key].append(post.publish_date)
            if not dry_run:
                if publisher is None and settings.publisher != "export":
                    from app.vk.publisher import get_publisher
                    publisher = get_publisher(settings)
                publish(post, g, settings, publisher)
            save_draft(post, out_dir)
            results.append((g.key, post))
        except NothingToPost as e:
            log.info("группа %s: пропуск — %s", g.key, e)
            results.append((g.key, e))
        except Exception as e:
            log.exception("группа %s: ошибка", g.key)
            results.append((g.key, e))
    from app.pipeline.export import export_posts

    export_posts(results, groups, run_dir)
    return results


def publish(post: Post, group: GroupConfig, settings: Settings, publisher: Publisher | None = None) -> None:
    """Постановка в отложку ВК (без --dry-run): через API или браузер — по settings.publisher.

    Браузер: при проверке на робота/недоступном Chrome пост остаётся в очереди (status=pending_browser)."""
    import os

    from dotenv import load_dotenv

    from app.sources.dedup import mark_used
    from app.vk.publisher import get_publisher

    load_dotenv(ROOT / ".env")
    if settings.publisher == "api" and not os.environ.get("VK_USER_TOKEN", "").strip():
        raise RuntimeError("VK_USER_TOKEN не задан: заполните .env (docs/SETUP_VK.md), "
                           "поставьте publisher: browser или запустите с --dry-run")
    if settings.publisher != "export" and not group.id:
        raise RuntimeError(f"у группы {group.key} не указан id в config/groups.yaml")
    if post.publish_date is None:
        raise RuntimeError(f"{group.key}: нет свободного слота публикации")
    db = ROOT / settings.paths.db
    init_db(db)
    post_id: int | None = None
    if settings.publisher == "export":
        post.status = "ready"
    else:
        publisher = publisher or get_publisher(settings)
    if settings.publisher != "export" and publisher.name == "browser":
        from app.vk.outbox import submit

        out = submit(db, group, post.text, post.image_path, post.publish_date, publisher, settings)
        post_id = out.vk_post_id or None
        post.status = {"scheduled": "scheduled", "pending": "pending_browser",
                       "expired": "expired", "failed": "failed"}[out.state]
        if out.state != "scheduled":
            post.meta["pending_kind"] = out.kind or out.state
            post.meta["pending_message"] = out.message
    elif settings.publisher != "export":
        post_id = publisher.schedule_post(abs(group.id), post.text,
                                          [post.image_path] if post.image_path else [], post.publish_date)
        post.status = "scheduled"
    post.meta["vk_post_id"] = post_id
    if post.status not in ("failed", "expired"):
        mark_used(db, SourceItem(group_key=group.key, title=post.meta.get("title", ""),
                                url=post.source_url), post_id, int(post.publish_date.timestamp()),
                  status=post.status)
    if post.status not in ("failed", "expired") and group.kind == "humor" and post.meta.get("topic_id"):
        mark_topic_used(db, group.key, post.meta["topic_id"])
