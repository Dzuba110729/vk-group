"""CLI: plan-day | run-bot | setup-groups | vk-check | doctor | sources-preview."""

import argparse
import logging
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from app.config import ROOT, load_groups, load_settings
from app.pipeline.models import NothingToPost, Post

log = logging.getLogger(__name__)

OK, FAIL = "OK  ", "FAIL"


def _which(name: str) -> str | None:
    from app.tool_paths import find_tool

    return find_tool(name)


WARN = "WARN"


def _init_logging() -> None:
    """Файл logs/app.log с ротацией + консоль (launchd пишет консоль в свой лог)."""
    from app.logging_setup import setup_logging, trim_launchd_logs

    try:
        log_dir = ROOT / load_settings().paths.logs
    except Exception:  # noqa: BLE001
        log_dir = ROOT / "logs"
    setup_logging(log_dir)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # в URL запросов виден токен бота
    trim_launchd_logs()


def describe_last_run(state: dict, now: datetime | None = None, tz: str = "Europe/Moscow",
                      stale_hours: float = 36) -> tuple[bool, str]:
    """(свежий_ли_прогон, строка) по data/state.json."""
    run = state.get("last_run")
    if not run:
        return False, "прогонов ещё не было"
    now = now or datetime.now(UTC)
    at = datetime.fromisoformat(run["at"])
    age_h = (now - at).total_seconds() / 3600
    mode = " dry-run" if run.get("dry_run") else ""
    text = (f"{at.astimezone(ZoneInfo(tz)):%d.%m %H:%M}{mode}: успешно {run.get('ok', 0)}, "
            f"ошибок {run.get('failed', 0)} ({age_h:.0f} ч назад)")
    return age_h <= stale_hours, text


def launchd_checks(status_fn=None, alive_fn=None) -> list[tuple[str, str, str]]:
    """[(OK|WARN, имя, подробности)] по агентам launchd и боту. Не влияют на код возврата doctor."""
    from app import launchd

    status_fn = status_fn or launchd.agent_status
    alive_fn = alive_fn or launchd.bot_process_alive
    rows: list[tuple[str, str, str]] = []
    hint = "scripts/install_launchd.sh (docs/AUTOSTART.md)"
    bot, plan = status_fn("bot"), status_fn("plan")
    if not bot["installed"]:
        rows.append((WARN, "launchd ru.vkgroup.bot", f"не установлен: {hint}"))
    elif not bot["loaded"]:
        rows.append((WARN, "launchd ru.vkgroup.bot", "plist есть, но агент не загружен"))
    else:
        rows.append((OK, "launchd ru.vkgroup.bot", "загружен"))
    if bot["pid"] or alive_fn():
        rows.append((OK, "бот жив", f"pid {bot['pid']}" if bot["pid"] else "процесс run-bot найден"))
    else:
        rows.append((WARN, "бот жив", "процесс run-bot не найден (запустите агент или run-bot)"))
    if not plan["installed"]:
        rows.append((WARN, "launchd ru.vkgroup.plan", f"не установлен: {hint}"))
    elif not plan["loaded"]:
        rows.append((WARN, "launchd ru.vkgroup.plan", "plist есть, но агент не загружен"))
    else:
        rows.append((OK, "launchd ru.vkgroup.plan", "загружен"))
    return rows


def run_doctor() -> int:
    try:
        settings = load_settings()
        model_dir = ROOT / settings.images.model_path
        tz = settings.schedule.timezone
    except Exception as e:  # noqa: BLE001
        print(f"[{FAIL}] config/settings.yaml: {e}")
        return 1
    env_path = ROOT / ".env"
    checks = [
        ("Python >=3.12", sys.version_info >= (3, 12), sys.version.split()[0]),
        (".env", env_path.is_file(), str(env_path) if env_path.is_file() else "нет; скопируйте .env.example"),
    ]
    required = {settings.llm.provider}
    if settings.images.provider == "codex":
        required.add("codex")
    if settings.publisher == "browser":
        required.add("claude")
    for tool in sorted(required - {"openai_api"}):
        found = _which(tool)
        checks.append((f"{tool} (CLI)", bool(found), found or "не найден"))
    if settings.images.provider == "mflux":
        mflux = _which("mflux-generate")
        checks.append(("mflux-generate", bool(mflux), mflux or "не найден"))
        model_ok = model_dir.is_dir() and any(model_dir.iterdir())
        checks.append((f"веса {model_dir}", model_ok, "есть" if model_ok else "нет"))
    env_keys = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID"]
    if settings.publisher == "lidfly":
        env_keys.append("LIDFLY_API_KEY")
    for key in env_keys:
        present = bool(os.environ.get(key) or _env_value(env_path, key))
        checks.append((key, present, "задан (значение скрыто)" if present else "не задан"))
    for name, ok, info in checks:
        print(f"[{OK if ok else FAIL}] {name}: {info}")
    bad = sum(1 for _, ok, _ in checks if not ok)
    print()
    warnings = 0
    for level, name, info in launchd_checks():
        print(f"[{level if level == OK else WARN}] {name}: {info}")
        warnings += level != OK
    from app.tg.state import is_paused, read_state

    state = read_state()
    fresh, text = describe_last_run(state, tz=tz)
    run_ok = fresh and not state.get("last_run", {}).get("failed", 0)
    warnings += not run_ok
    print(f"[{OK if run_ok else WARN}] последний прогон: {text}")
    if is_paused():
        print(f"[{WARN}] планирование на паузе (/resume в Telegram)")
    if settings.publisher == "export":
        print("[OK  ] публикация отключена: только локальный пакет для LidFly (publisher: export)")
    elif settings.publisher == "lidfly":
        print("[OK  ] публикация через LidFly включена; проверка соединения: scripts/run.sh lidfly-check")
    elif settings.publisher == "api" and not (
        os.environ.get("VK_USER_TOKEN", "").strip() or _env_value(env_path, "VK_USER_TOKEN")
    ):
        print(f"[{WARN}] VK_USER_TOKEN пуст: plan-day работает как dry-run (превью в Telegram)")
    summary = f"проблем: {bad}" if bad else (f"есть предупреждения: {warnings}" if warnings else "всё в порядке")
    print(f"\nИтог: {summary}")
    return 1 if bad else 0


def _env_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _env_value(path: Path, key: str) -> str:
    for line in _env_text(path).splitlines():
        k, _, v = line.partition("=")
        if k.strip() == key:
            return v.strip().strip("\"'")
    return ""


def run_vk_check() -> int:
    from app.vk.client import VKClient
    from app.vk.errors import VKError

    load_dotenv(ROOT / ".env")
    token = os.environ.get("VK_USER_TOKEN", "").strip()
    if not token:
        print(
            "VK_USER_TOKEN не задан. Получите токен по docs/SETUP_VK.md и впишите его в .env "
            "(VK_USER_TOKEN=...), затем повторите: uv run python -m app.main vk-check"
        )
        return 1
    ids: dict[int, str] = {}
    for part in os.environ.get("VK_GROUP_IDS", "").split(","):
        if part.strip().lstrip("-").isdigit():
            ids[abs(int(part))] = ""
    try:
        for g in load_groups():
            if g.id:
                ids[abs(g.id)] = g.key
    except Exception as e:  # noqa: BLE001
        print(f"[{FAIL}] config/groups.yaml: {e}")
    try:
        vk = VKClient(token)
        user = vk.get_user()
        print(f"[{OK}] токен рабочий: {user.get('first_name')} {user.get('last_name')} (id {user['id']})")
        if not ids:
            print("id групп не заданы: укажите VK_GROUP_IDS в .env или id в config/groups.yaml")
            return 1
        bad = 0
        for gid in sorted(ids):
            try:
                info = vk.get_group_info(gid)
            except VKError as e:
                bad += 1
                print(f"[{FAIL}] группа {gid}: {e}")
                continue
            can = bool(info.get("can_post")) and info.get("admin_level", 0) >= 2
            bad += not can
            note = "можно публиковать" if can else "НЕТ прав на публикацию (нужен админ/редактор)"
            print(f"[{OK if can else FAIL}] {info.get('name', gid)} (id {gid}): {note}")
        return 1 if bad else 0
    except VKError as e:
        print(f"[{FAIL}] {e}")
        return 1


def run_sources_preview(group_key: str, top: int = 8, images: bool = True) -> int:
    from datetime import UTC, datetime
    from datetime import date as _date

    from app.db import init_db
    from app.sources import holidays, ideas, rss
    from app.sources.dedup import filter_new
    from app.sources.ranking import top_candidates

    groups = {g.key: g for g in load_groups()}
    group = groups.get(group_key)
    if not group:
        print(f"[{FAIL}] нет группы {group_key!r}; есть: {', '.join(groups)}")
        return 1
    settings = load_settings()
    db = ROOT / settings.paths.db
    if group.kind == "humor":
        init_db(db)
        t = ideas.pick_topic(db, group.key, mark=False)
        print(f"Тема: {t.title} [{t.format}] (id {t.id}); без пометки использования")
        return 0
    if group.kind == "cards":
        for o in holidays.upcoming(_date.today(), 7):
            print(f"{o.date}  {o.kind:7} {o.name}  {o.part}")
        return 0
    stats: dict[str, int | str] = {}
    items = rss.collect_group(group, stats=stats)
    for url, n in stats.items():
        print(f"  {url}: {n}")
    new = filter_new(db if db.exists() else None, items)
    top_items = top_candidates(new, group, n=top, now=datetime.now(UTC))
    if images:
        rss.enrich_images([i for i in top_items if not i.image_url])
    print(f"\nСобрано {len(items)}, новых {len(new)}, топ {len(top_items)}:\n")
    for n, it in enumerate(top_items, 1):
        when = it.published_at.strftime("%d.%m %H:%M") if it.published_at else "?"
        print(f"{n}. {it.title}\n   {when} | {it.url}\n   img: {it.image_url or '-'}")
        print(f"   {it.summary[:160]}\n")
    return 0 if top_items else 1


def run_bot() -> int:
    from app.tg.bot import run_bot as _run

    _init_logging()
    return _run()


def run_lidfly_check() -> int:
    """Только чтение: авторизация, список сообществ и текущие роли."""
    from app.integrations.lidfly import LidFlyClient, LidFlyError

    try:
        with LidFlyClient() as client:
            result = client.communities()
    except LidFlyError as e:
        print(f"[{FAIL}] {e}")
        return 1
    found = {g["group_id"]: g for g in result["communities"]}
    bad = not result["complete"]
    for group in load_groups():
        info = found.get(abs(group.id))
        ok = bool(info and info.get("role") in ("admin", "editor"))
        bad = bad or not ok
        role = info.get("role") if info else "нет подключения"
        print(f"[{OK if ok else FAIL}] {group.key} ({abs(group.id)}): {role}")
    print("LidFly подключён только для чтения. Публикации отключены.")
    return int(bad)


def _notify(results, groups, dry_run: bool, explicit: bool, *, notification_day=None) -> None:
    """Отчёты в Telegram. Без токена: тихо пропускаем, а при явном --notify — подсказка."""
    from app.tg.notify import TelegramConfig, TelegramNotConfigured, notify_results_sync

    try:
        cfg = TelegramConfig.from_env()
    except TelegramNotConfigured as e:
        if explicit:
            print(f"[{FAIL}] Telegram: {e}")
        return
    tz = load_settings().schedule.timezone
    if not notify_results_sync(cfg, results, groups, dry_run=dry_run, tz=tz,
                               notification_day=notification_day):
        print(f"[{FAIL}] Telegram: отчёты не отправлены (подробности в логе)")


def _plan_alert(text: str, *, receipt_key=None) -> None:
    """Алерт в Telegram о срыве прогона; без настроенного бота — только в лог."""
    from app.tg.notify import TelegramConfig, TelegramNotConfigured, send_text_sync

    try:
        send_text_sync(TelegramConfig.from_env(), text, receipt_key=receipt_key)
    except TelegramNotConfigured:
        log.warning("Telegram не настроен, алерт не отправлен: %s", text)


def _retry_queue_first(settings, groups) -> None:
    """Перед новым прогоном пробуем дослать то, что осталось в очереди браузера с прошлых раз."""
    from app.db import init_db, queue_pending
    from app.vk.outbox import retry_pending
    from app.vk.publisher import get_publisher

    db = ROOT / settings.paths.db
    init_db(db)
    if not queue_pending(db):
        return
    try:
        rep = retry_pending(db, get_publisher(settings), settings, groups)
    except Exception as e:
        log.exception("очередь браузера: повтор упал")
        _plan_alert(f"⚠️ Очередь браузера: повтор не удался ({type(e).__name__}: {e})"[:600])
        return
    _plan_alert("🔁 Дослал очередь браузера перед прогоном.\n" + rep.text())


def _pending_alert(results) -> str:
    kinds = {r.meta.get("pending_kind") for _, r in results
             if isinstance(r, Post) and r.status == "pending_browser"}
    if not kinds:
        return ""
    from app.vk.outbox import HUMAN_MSG, UNAVAILABLE_MSG

    if "needs_human" in kinds:
        return HUMAN_MSG
    if "unavailable" in kinds:
        return UNAVAILABLE_MSG
    return "⏳ Часть постов ждёт в очереди браузера (лимит за прогон или сбой). Они уйдут при /retry."


def run_plan_day(dry_run: bool, group: str | None, hours: int | None, source_photo: bool = False,
                 count: int = 1, notify: bool = False, force: bool = False,
                 scheduled: bool = False) -> int:
    """Код возврата: 0 — ок (пропуски без новостей не ошибка), 1 — ошибки/таймаут, 75 — уже идёт."""
    from app.pipeline.run import plan_day
    from app.runtime import (
        EX_TEMPFAIL,
        AlreadyRunning,
        RunTimeout,
        build_summary,
        local_day,
        run_deadline,
        run_lock,
        scheduled_skip_reason,
    )
    from app.tg.state import is_paused, mark_scheduled, read_state, record_run

    _init_logging()
    load_dotenv(ROOT / ".env")
    settings = load_settings()
    hours = hours if hours is not None else settings.schedule.plan_ahead_hours
    if scheduled and settings.publisher == "lidfly":
        count = 1
    if hours <= 0 or count <= 0:
        print(f"[{FAIL}] --hours и --count должны быть положительными")
        return 1
    tz = settings.schedule.timezone
    groups = load_groups()
    if source_photo:
        for g in groups:
            if g.kind == "news" and g.key == "cars":
                g.use_source_photo = True
    now = datetime.now(UTC)
    if scheduled and not force:
        reason = scheduled_skip_reason(now, tz, settings.schedule.plan_time, read_state())
        if reason:
            log.info("плановый запуск пропущен: %s", reason)
            print(f"Плановый запуск пропущен: {reason}.")
            return 0
    if not dry_run and not force and is_paused():
        print("Планирование на паузе (/pause в Telegram). Снимите паузой /resume или запустите с --force.")
        return 0
    dry_reason = ""
    if not dry_run and settings.publisher == "api" and not os.environ.get("VK_USER_TOKEN", "").strip():
        dry_run, notify = True, True
        dry_reason = "VK_USER_TOKEN не задан"
        log.warning("VK_USER_TOKEN не задан — работаю в режиме DRY-RUN: посты в ВК НЕ ставятся, "
                    "превью придут в Telegram. Токен: docs/SETUP_VK.md")
        print("VK_USER_TOKEN не задан: режим dry-run (посты в ВК не ставятся, превью — в Telegram).")
    from app.images.textcheck import get_text_checker

    started = time.monotonic()
    try:
        with run_lock():
            if scheduled and not force:
                reason = scheduled_skip_reason(datetime.now(UTC), tz, settings.schedule.plan_time, read_state())
                if reason:
                    log.info("плановый запуск пропущен под lock: %s", reason)
                    return 0
            log.info("plan-day старт (dry_run=%s, scheduled=%s, таймаут %d мин)", dry_run, scheduled,
                     settings.schedule.run_timeout_min)
            try:
                with run_deadline(settings.schedule.run_timeout_min * 60):
                    if not dry_run and settings.publisher == "browser":
                        _retry_queue_first(settings, groups)
                    results = plan_day(dry_run=dry_run, group_key=group, hours=hours, groups=groups,
                                       count=count, text_checker=get_text_checker(settings), scheduled=scheduled)
            except ValueError as e:
                print(f"[{FAIL}] {e}")
                return 1
            except RunTimeout as e:
                log.error("plan-day: %s", e)
                print(f"[{FAIL}] {e}")
                record_run(0, 1, dry_run, [str(e)])
                _plan_alert(f"⏱ plan-day прерван: {e}. Часть постов могла уже встать в отложку — "
                            "проверьте /status. Логи: logs/app.log")
                return 1
            except Exception as e:
                log.exception("plan-day упал")
                print(f"[{FAIL}] plan-day упал: {type(e).__name__}: {e}")
                record_run(0, 1, dry_run, [f"{type(e).__name__}: {e}"[:200]])
                _plan_alert(f"🔥 plan-day упал: {type(e).__name__}: {e}"[:600] + "\nЛоги: logs/app.log")
                return 1
    except AlreadyRunning as e:
        log.warning("plan-day не запущен: %s", e)
        print(f"Пропуск: {e}.")
        return EX_TEMPFAIL
    elapsed = time.monotonic() - started
    bad = 0
    errors: list[str] = []
    for key, res in results:
        if isinstance(res, NothingToPost):
            print(f"[SKIP] {key}: {res}")
        elif isinstance(res, Exception):
            bad += 1
            errors.append(f"{key}: {type(res).__name__}: {res}"[:200])
            print(f"[{FAIL}] {key}: {type(res).__name__}: {res}")
        else:
            when = res.publish_date.strftime("%d.%m %H:%M") if res.publish_date else "-"
            print(f"[{OK}] {key}: {res.status}, слот {when}, {res.image_path}")
            if res.status in ("failed", "expired", "pending_browser"):
                bad += 1
                errors.append(f"{key}: {res.status}")
    ok = sum(isinstance(r, Post) and (dry_run or r.status in ("scheduled", "ready"))
             for _, r in results)
    record_run(ok, bad, dry_run, errors)
    if scheduled and not dry_run and group is None and ok and not bad and ok == len(results):
        mark_scheduled(local_day(now, tz))
    if notify or (not dry_run and settings.publisher != "export"):
        notification_day = local_day(now, tz) if scheduled and not dry_run else None
        notify_options = {"notification_day": notification_day} if notification_day else {}
        _notify(results, groups, dry_run, explicit=notify, **notify_options)
        summary = build_summary(results, dry_run=dry_run, elapsed=elapsed, tz=tz, dry_reason=dry_reason,
                                exit_code=1 if bad else 0, preparation=settings.publisher == "export")
        # Длительность и счётчики кандидатов меняются без смены результата.
        signature = repr([(key, res.status, res.meta.get("vk_post_id"), res.text)
                          if isinstance(res, Post) else
                          (key, type(res).__name__, "" if isinstance(res, NothingToPost) else str(res))
                          for key, res in results])
        summary_options = ({"receipt_key": f"{notification_day}:summary:{signature}"}
                           if notification_day else {})
        _plan_alert(summary, **summary_options)
        pending = _pending_alert(results)
        if pending and not dry_run:
            _plan_alert(pending)
    return 1 if bad else 0


def run_setup_groups(group_key: str | None, apply: bool, yes: bool, no_images: bool = False,
                     regen_images: bool = False, regen_texts: bool = False) -> int:
    import logging

    from app.pipeline import branding

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(ROOT / ".env")
    groups = load_groups(include_disabled=True)
    chosen = [g for g in groups if group_key in (None, g.key)]
    if not chosen:
        print(f"[{FAIL}] нет группы {group_key!r}; есть: {', '.join(g.key for g in groups)}")
        return 1
    token = os.environ.get("VK_USER_TOKEN", "").strip()
    readme = branding.SETUP_DIR / "README.md"
    if apply and not token:
        print("VK_USER_TOKEN не задан: применить оформление через API нельзя. Пакет всё равно "
              f"будет подготовлен; загрузите вручную по {readme.relative_to(ROOT)} (см. docs/SETUP_VK.md).")
        apply = False
    from app.llm.factory import get_llm

    images = None
    if not no_images:
        from app.images.factory import get_images

        images = get_images(load_settings().images)
    overrides = branding.load_overrides()
    bad = 0
    for g in chosen:
        if apply and not g.enabled:
            print(f"[{FAIL}] {g.key}: группа выключена; сначала проверьте ID и подключение LidFly")
            bad += 1
            continue
        try:
            out = branding.build_package(g, get_llm(g), images, override=overrides.get(g.key),
                                         regen_images=regen_images, regen_texts=regen_texts)
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"[{FAIL}] {g.key}: {type(e).__name__}: {e}")
            continue
        print(f"[{OK}] {g.key}: {out.relative_to(ROOT)}")
    branding.write_readme(groups)
    print(f"\nЧек-лист: {readme.relative_to(ROOT)}")
    if apply:
        from app.vk.client import VKClient

        vk = VKClient(token)

        def confirm(label: str) -> bool:
            return yes or input(f"  Выполнить: {label}? [y/N] ").strip().lower() in ("y", "yes", "д", "да")

        for g in chosen:
            gid = branding.resolve_group_id(g, groups)
            if not gid:
                print(f"[{FAIL}] {g.key}: не задан id группы (config/groups.yaml или VK_GROUP_IDS)")
                bad += 1
                continue
            print(f"\n{g.key} (id {gid}):")
            res = branding.apply_package(vk, g, gid, branding.SETUP_DIR / g.key, confirm)
            bad += sum(1 for _, ok in res if not ok and yes)
    elif not token:
        print("Без VK_USER_TOKEN оформление загружается вручную — следуйте чек-листу выше.")
    return 1 if bad else 0


COMMANDS = {
    "plan-day": ("Сгенерировать посты (--dry-run: только в out/)", None),
    "run-bot": ("Запустить Telegram-бота", run_bot),
    "setup-groups": ("Оформление групп (пакет в out/setup/, --apply — применить через API)", None),
    "vk-check": ("Проверить токен и доступ к группам ВК", run_vk_check),
    "doctor": ("Проверить окружение", run_doctor),
    "lidfly-check": ("Проверить подключение LidFly и права на сообщества (только чтение)", run_lidfly_check),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.main", description="Автопостинг в группы ВК")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (help_, _) in COMMANDS.items():
        sub.add_parser(name, help=help_)
    pd = sub.choices["plan-day"]
    pd.add_argument("--dry-run", action="store_true", help="не слать в ВК, только out/ (draft)")
    pd.add_argument("--group", help="ключ группы (по умолчанию все)")
    pd.add_argument("--hours", type=int, default=None, help="горизонт из настроек (или указать часы)")
    pd.add_argument("--count", type=int, default=1, help="сколько постов на группу (out/<day>/<key>, <key>-2, …)")
    pd.add_argument("--notify", action="store_true", help="прислать превью в Telegram (с --dry-run — без кнопок)")
    pd.add_argument("--scheduled", action="store_true",
                    help="запуск от launchd: не раньше plan_time и один раз в день (--force отключает)")
    pd.add_argument("--force", action="store_true", help="игнорировать паузу (/pause)")
    pd.add_argument("--source-photo", action="store_true", help="cars: фото источника вместо генерации")
    sg = sub.choices["setup-groups"]
    sg.add_argument("--group", help="ключ группы (по умолчанию все)")
    sg.add_argument("--apply", action="store_true", help="применить через API ВК (нужен VK_USER_TOKEN)")
    sg.add_argument("--yes", action="store_true", help="не спрашивать подтверждение каждого действия")
    sg.add_argument("--no-images", action="store_true", help="только тексты, без картинок")
    sg.add_argument("--regen-images", action="store_true", help="перегенерировать картинки (иначе берутся готовые)")
    sg.add_argument("--regen-texts", action="store_true", help="заново написать тексты (иначе из branding.json)")
    sp = sub.add_parser("sources-preview", help="Показать топ кандидатов группы (этап 6)")
    sp.add_argument("group")
    sp.add_argument("--top", type=int, default=8)
    sp.add_argument("--no-images", action="store_true", help="не искать og:image")
    args = parser.parse_args(argv)
    if args.command == "sources-preview":
        return run_sources_preview(args.group, args.top, not args.no_images)
    if args.command == "setup-groups":
        return run_setup_groups(args.group, args.apply, args.yes, args.no_images, args.regen_images,
                                args.regen_texts)
    if args.command == "plan-day":
        return run_plan_day(args.dry_run, args.group, args.hours, args.source_photo, args.count,
                            args.notify, args.force, args.scheduled)
    return COMMANDS[args.command][1]()


if __name__ == "__main__":
    sys.exit(main())
