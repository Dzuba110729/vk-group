"""Telegram-бот: слушается только TELEGRAM_ADMIN_ID. Команды и кнопки отчётов."""

import asyncio
import functools
import logging
import sys
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from app.config import ROOT, load_groups, load_settings
from app.llm.factory import OVERRIDE_PATH, PROVIDERS, read_override, write_override
from app.tg import actions
from app.tg.notify import (
    TelegramConfig,
    describe_error,
    parse_callback,
    send_report,
)
from app.tg.state import STATE_PATH, is_paused, read_state, set_paused
from app.vk.errors import VKError
from app.vk.publisher import Publisher, PublisherError, get_publisher

log = logging.getLogger(__name__)

HELP = (
    "Команды:\n"
    "/status — что в отложке ВК на сутки, последний прогон, провайдер ИИ\n"
    "/pause, /resume — приостановить / возобновить ежедневное планирование\n"
    "/provider [claude|codex|openai_api|auto] — показать или сменить ИИ (auto — по конфигу)\n"
    "/plan_now [группа] — запустить планирование сейчас\n"
    "/retry — дослать посты из очереди браузера (после проверки ВК в Chrome)\n"
    "/help — эта справка"
)


def admin_only(handler):
    """Чужим — полное молчание (без ответа, без логов с содержимым)."""
    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or user.id != context.bot_data["admin_id"]:
            log.info("игнорирую сообщение от постороннего")
            return None
        return await handler(update, context)

    return wrapper


def _vk(context) -> Publisher:
    if "vk_factory" in context.bot_data:
        return context.bot_data["vk_factory"]()
    return get_publisher(load_settings())


def _provider_line() -> str:
    ov = read_override(OVERRIDE_PATH)
    if ov.get("provider"):
        return f"{ov['provider']} (переопределён через /provider)"
    return f"{load_settings().llm.provider} (из config/settings.yaml)"


def _fmt_last_run(state: dict) -> str:
    run = state.get("last_run")
    if not run:
        return "ещё не было"
    tz = ZoneInfo(load_settings().schedule.timezone)
    at = datetime.fromisoformat(run["at"]).astimezone(tz).strftime("%d.%m %H:%M")
    mode = " (dry-run)" if run.get("dry_run") else ""
    line = f"{at}{mode}: успешно {run['ok']}, ошибок {run['failed']}"
    if run.get("errors"):
        line += "\n   " + "\n   ".join(run["errors"])
    return line


@admin_only
async def cmd_start(update, context):
    await update.message.reply_text("Привет! Я слушаюсь только вас.\n\n" + HELP)


@admin_only
async def cmd_help(update, context):
    await update.message.reply_text(HELP)


@admin_only
async def cmd_status(update, context):
    settings = load_settings()
    tz = ZoneInfo(settings.schedule.timezone)
    lines = ["⏸ Планирование ПРИОСТАНОВЛЕНО (/resume)" if is_paused(STATE_PATH) else "▶️ Планирование включено"]
    if settings.publisher == "export" and "vk_factory" not in context.bot_data:
        lines.append("\nМатериалы готовятся локально для LidFly. Публикация отключена.")
        lines.append(f"\nПоследний прогон: {_fmt_last_run(read_state(STATE_PATH))}")
        lines.append(f"Провайдер ИИ: {_provider_line()}")
        await update.message.reply_text("\n".join(lines))
        return
    try:
        vk = _vk(context)
    except (VKError, PublisherError) as e:
        vk = None
        lines.append(f"\nВК: {e}")
    if vk is not None and vk.name == "browser":  # не гоняем браузер ради /status: берём из очереди
        from app.db import init_db, queue_pending

        db = ROOT / settings.paths.db
        init_db(db)
        pend = queue_pending(db)
        lines.append(f"\nПубликация через браузер. В очереди ждут: {len(pend)}"
                     + "".join(f"\n• {r['group_key']} на "
                               f"{datetime.fromtimestamp(r['publish_date'], tz=UTC).astimezone(tz):%d.%m %H:%M}"
                               f" ({(r['last_error'] or '')[:60]})" for r in pend))
        vk = None
    if vk:
        lines.append("\nВ отложке ВК на ближайшие 24 ч:")
        for g in load_groups():
            if not g.id:
                lines.append(f"• {g.key}: id группы не задан")
                continue
            try:
                items = await asyncio.to_thread(actions.upcoming, vk, g, 24)
            except VKError as e:
                lines.append(f"• {g.key}: ошибка ВК — {e}")
                continue
            times = ", ".join(datetime.fromtimestamp(i["date"], tz=UTC).astimezone(tz).strftime("%H:%M")
                              for i in items) or "пусто"
            lines.append(f"• {g.key}: {len(items)} — {times}")
    lines.append(f"\nПоследний прогон: {_fmt_last_run(read_state(STATE_PATH))}")
    lines.append(f"Провайдер ИИ: {_provider_line()}")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def cmd_pause(update, context):
    set_paused(True, STATE_PATH)
    await update.message.reply_text("⏸ Пауза. Ежедневное планирование не будет запускаться. "
                                    "Уже поставленные в отложку посты выйдут — удалите их кнопкой, если нужно.")


@admin_only
async def cmd_resume(update, context):
    set_paused(False, STATE_PATH)
    await update.message.reply_text("▶️ Планирование возобновлено.")


@admin_only
async def cmd_provider(update, context):
    args = context.args or []
    if not args:
        await update.message.reply_text(
            f"Сейчас: {_provider_line()}\nСменить: /provider claude | codex | openai_api | auto")
        return
    name = args[0].lower()
    if name == "auto":
        write_override(None, OVERRIDE_PATH)
        await update.message.reply_text(f"Переопределение снято. Сейчас: {_provider_line()}")
    elif name in PROVIDERS:
        write_override(name, OVERRIDE_PATH)
        await update.message.reply_text(f"✅ Провайдер ИИ: {name}. Применится к следующим постам.")
    else:
        await update.message.reply_text(f"Неизвестный провайдер «{name}». Допустимо: {', '.join(PROVIDERS)}, auto")


@admin_only
async def cmd_retry(update, context):
    from app.db import init_db
    from app.vk.outbox import retry_pending

    lock: asyncio.Lock = context.bot_data.setdefault("retry_lock", asyncio.Lock())
    if lock.locked():
        await update.message.reply_text("Повтор уже идёт, дождитесь итога.")
        return
    settings = load_settings()
    try:
        publisher = _vk(context)
    except (VKError, PublisherError) as e:
        await update.message.reply_text(str(e))
        return
    db = ROOT / settings.paths.db
    init_db(db)
    await update.message.reply_text("🔁 Досылаю очередь через Chrome. Это может занять несколько минут…")
    async with lock:
        try:
            rep = await asyncio.to_thread(retry_pending, db, publisher, settings, load_groups())
        except (PublisherError, OSError) as e:
            await update.message.reply_text(f"⚠️ Не вышло: {e}")
            return
    await update.message.reply_text(rep.text() if (rep.done or rep.pending or rep.expired or rep.failed)
                                    else "Очередь пуста.")


async def _run_plan_now(app_bot, chat_id: int, group: str | None, bot_data: dict) -> None:
    cmd = [sys.executable, "-m", "app.main", "plan-day", "--force"] + (["--group", group] if group else [])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=ROOT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        tail = out.decode("utf-8", "replace").strip().splitlines()[-12:]
        # итог по постам приходит отчётами от самого plan-day; тут — только статус процесса
        head = "✅ Планирование завершено." if proc.returncode == 0 else f"⚠️ Планирование завершилось с кодом {proc.returncode}."
        summary = "\n".join(line for line in tail if line.startswith("[") or "не задан" in line)
        await app_bot.send_message(chat_id, f"{head}\n{summary}".strip())
    except Exception as e:  # noqa: BLE001
        await app_bot.send_message(chat_id, describe_error("plan_now", e) or str(e))
    finally:
        bot_data["plan_task"] = None


@admin_only
async def cmd_plan_now(update, context):
    task = context.bot_data.get("plan_task")
    if task and not task.done():
        await update.message.reply_text("Планирование уже идёт, дождитесь итога.")
        return
    group = context.args[0] if context.args else None
    if group and group not in {g.key for g in load_groups()}:
        await update.message.reply_text("Нет такой группы. Есть: " + ", ".join(g.key for g in load_groups()))
        return
    await update.message.reply_text(
        f"🚀 Запускаю планирование{f' для {group}' if group else ''}. Это 5–20 минут; отчёты придут по мере готовности.")
    context.bot_data["plan_task"] = asyncio.create_task(
        _run_plan_now(context.bot, update.effective_chat.id, group, context.bot_data))


async def _finish_message(query, note: str) -> None:
    """Дописывает итог к тексту сообщения и убирает кнопки."""
    base = query.message.text or query.message.caption or ""
    await query.edit_message_text((base + "\n\n" + note)[:4000], reply_markup=None)


@admin_only
async def on_button(update, context):
    query = update.callback_query
    parsed = parse_callback(query.data or "")
    if not parsed:
        await query.answer("Неизвестная кнопка")
        return
    action, group_key, vk_post_id = parsed
    groups = {g.key: g for g in load_groups()}
    group = groups.get(group_key)
    if group is None:
        await query.answer("Группа не найдена в конфиге", show_alert=True)
        return
    settings = load_settings()
    try:
        vk = _vk(context)
    except (VKError, PublisherError) as e:
        await query.answer(str(e), show_alert=True)
        return
    if action == "del":
        await query.answer("Удаляю…")
        try:
            await asyncio.to_thread(actions.delete_scheduled, group, vk_post_id, vk, settings)
        except Exception as e:  # noqa: BLE001
            await query.message.reply_text(describe_error(group_key, e) or str(e))
            return
        await _finish_message(query, "🗑 Удалён из отложки ВК")
        return
    # rg: перегенерировать
    lock: asyncio.Lock = context.bot_data.setdefault("heavy_lock", asyncio.Lock())
    if lock.locked():
        await query.answer("Уже идёт другая генерация, подождите", show_alert=True)
        return
    await query.answer("Собираю новый пост…")
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"🔁 {group_key}: собираю новый пост на тот же слот (2–5 минут)…")
    async with lock:
        try:
            regen = context.bot_data.get("regenerate", actions.regenerate)
            post = await asyncio.to_thread(regen, group, vk_post_id, vk, settings)
        except Exception as e:
            log.exception("перегенерация %s", group_key)
            await query.message.reply_text(
                (describe_error(group_key, e) or f"{group_key}: не нашёл подходящего материала")
                + "\nСтарый пост остался в отложке.")
            return
    await _finish_message(query, "🔁 Заменён новым (ниже)")
    await send_report(context.bot, update.effective_chat.id, post, group, tz=settings.schedule.timezone)


def build_application(cfg: TelegramConfig) -> Application:
    app = Application.builder().token(cfg.token).build()
    app.bot_data["admin_id"] = cfg.admin_id
    for name, fn in (("start", cmd_start), ("help", cmd_help), ("status", cmd_status),
                     ("pause", cmd_pause), ("resume", cmd_resume), ("provider", cmd_provider),
                     ("plan_now", cmd_plan_now), ("retry", cmd_retry)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    return app


def run_bot() -> int:
    from app.tg.notify import TelegramNotConfigured

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # в URL запросов виден токен бота
    try:
        cfg = TelegramConfig.from_env()
    except TelegramNotConfigured as e:
        print(e)
        return 1
    print("Бот запущен. Остановить: Ctrl+C. Напишите ему /start в Telegram.")
    build_application(cfg).run_polling(allowed_updates=["message", "callback_query"])
    return 0
