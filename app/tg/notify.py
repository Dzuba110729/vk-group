"""Отчёты о постах и алерты в Telegram (картинка + превью + кнопки)."""

import asyncio
import hashlib
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import ROOT, GroupConfig
from app.llm.base import LLMAuthError, LLMRateLimitError
from app.pipeline.models import NothingToPost, Post
from app.tg.receipts import send_once
from app.vk.errors import VKAuthError, VKCaptchaError, VKLimitError

log = logging.getLogger(__name__)

SETUP_DOC = "docs/SETUP_TELEGRAM.md"
PREVIEW_LIMIT = 3500  # сообщение в Telegram — до 4096 символов
MIN_FREE_GB = 5.0


class TelegramNotConfigured(Exception):
    """Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_ID."""


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    admin_id: int

    @classmethod
    def from_env(cls) -> "TelegramConfig":
        load_dotenv(ROOT / ".env")
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        admin = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
        if not token:
            raise TelegramNotConfigured(
                "TELEGRAM_BOT_TOKEN не задан. Создайте бота у @BotFather и впишите токен в .env "
                f"(TELEGRAM_BOT_TOKEN=...). Пошаговая инструкция: {SETUP_DOC}"
            )
        if not admin.lstrip("-").isdigit():
            raise TelegramNotConfigured(
                "TELEGRAM_ADMIN_ID не задан или не число. Узнайте свой ID у @userinfobot и впишите "
                f"в .env (TELEGRAM_ADMIN_ID=...). Инструкция: {SETUP_DOC}"
            )
        return cls(token, int(admin))


# ---- форматирование ----
def fmt_date(dt: datetime | None, tz: str = "Europe/Moscow") -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%d.%m.%Y %H:%M") if dt else "слот не найден"


def report_header(post: Post, group: GroupConfig, tz: str = "Europe/Moscow", dry_run: bool = False) -> str:
    status = "🧪 черновик (в ВК не отправлен)" if dry_run else "✅ в отложке ВК"
    if post.status == "pending_browser":
        status = "⏳ в очереди: ждёт браузер (/retry)"
    elif post.status == "ready":
        status = "📦 подготовлен для LidFly (не опубликован)"
    elif post.status in ("failed", "expired"):
        status = f"❌ не опубликован: {post.status}"
    return (f"📌 {group.title} ({group.key})\n🕒 Публикация: {fmt_date(post.publish_date, tz)}\n{status}")


def report_text(post: Post, group: GroupConfig, tz: str = "Europe/Moscow", dry_run: bool = False) -> str:
    """Полный текст отчёта: заголовок + превью текста поста (обрезается до лимита Telegram)."""
    head = report_header(post, group, tz, dry_run)
    body = post.text if len(post.text) <= PREVIEW_LIMIT else post.text[:PREVIEW_LIMIT].rstrip() + "…"
    return f"{head}\n\n{body}"


def callback_data(action: str, group_key: str, vk_post_id: int) -> str:
    """del|rg:<ключ группы>:<id записи ВК> — влезает в лимит 64 байта."""
    return f"{action}:{group_key}:{vk_post_id}"


def parse_callback(data: str) -> tuple[str, str, int] | None:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] not in ("del", "rg") or not parts[2].isdigit():
        return None
    return parts[0], parts[1], int(parts[2])


def report_keyboard(post: Post, group: GroupConfig) -> InlineKeyboardMarkup | None:
    vk_id = post.meta.get("vk_post_id")
    if not vk_id or post.status != "scheduled":
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Удалить", callback_data=callback_data("del", group.key, vk_id)),
        InlineKeyboardButton("🔁 Перегенерировать", callback_data=callback_data("rg", group.key, vk_id)),
    ]])


# ---- отправка ----
async def send_report(bot: Bot, chat_id: int, post: Post, group: GroupConfig, *,
                      tz: str = "Europe/Moscow", dry_run: bool = False,
                      receipt_key: str | None = None) -> None:
    """Картинка (с короткой шапкой) + сообщение с превью текста и кнопками (если пост в отложке)."""
    keyboard = None if dry_run else report_keyboard(post, group)
    image = Path(post.image_path) if post.image_path else None
    if image and image.is_file():
        async def photo():
            with image.open("rb") as f:
                await bot.send_photo(chat_id, f, caption=report_header(post, group, tz, dry_run))
        photo_key = (f"{receipt_key}:photo:{hashlib.sha256(image.read_bytes()).hexdigest()}"
                     if receipt_key else None)
        await send_once(photo_key, photo)
        body = post.text if len(post.text) <= PREVIEW_LIMIT else post.text[:PREVIEW_LIMIT] + "…"
        await send_once(f"{receipt_key}:text" if receipt_key else None,
                        lambda: bot.send_message(chat_id, body, reply_markup=keyboard,
                                                 disable_web_page_preview=True))
    else:
        await send_once(f"{receipt_key}:text" if receipt_key else None,
                        lambda: bot.send_message(chat_id, report_text(post, group, tz, dry_run),
                                                 reply_markup=keyboard, disable_web_page_preview=True))


async def send_alert(bot: Bot, chat_id: int, text: str) -> None:
    await bot.send_message(chat_id, text[:4000], disable_web_page_preview=True)


# ---- алерты по исключениям ----
def describe_error(group_key: str, exc: BaseException) -> str | None:
    """Человеческий алерт по исключению конвейера; None — «ничего страшного» (нет новостей)."""
    if isinstance(exc, NothingToPost):
        return None
    if isinstance(exc, LLMAuthError):
        return "🔑 Авторизация ИИ истекла — проверьте вход выбранного провайдера (Codex: codex login)."
    if isinstance(exc, LLMRateLimitError):
        return "⏳ Исчерпан лимит подписки ИИ. Подождите или переключитесь: /provider codex"
    if isinstance(exc, VKAuthError):
        return "🔑 VK токен протух или без прав. Получите новый по docs/SETUP_VK.md и проверьте: vk-check."
    if isinstance(exc, VKCaptchaError):
        return "🧩 ВК требует капчу — зайдите в ВК вручную и подтвердите действие."
    if isinstance(exc, VKLimitError):
        return f"📦 {group_key}: лимит отложенных записей ВК исчерпан."
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return "💾 Диск заполнен — освободите место."
    return f"⚠️ {group_key}: {type(exc).__name__}: {exc}"[:600]


def disk_alert(path: Path = ROOT, min_free_gb: float = MIN_FREE_GB) -> str | None:
    free = shutil.disk_usage(path).free / 1e9
    if free < min_free_gb:
        return f"💾 Диск заполняется: свободно {free:.1f} ГБ (нужно ≥ {min_free_gb:.0f} ГБ для картинок)."
    return None


async def notify_results(cfg: TelegramConfig, results: list[tuple[str, Post | Exception]],
                         groups: list[GroupConfig], *, dry_run: bool, tz: str = "Europe/Moscow",
                         notification_day: str | None = None) -> None:
    """Отчёт по итогам plan-day: пост на каждую удачную группу + алерты по ошибкам (без дублей)."""
    by_key = {g.key: g for g in groups}
    async with Bot(cfg.token) as bot:
        alerts: list[str] = []
        for key, res in results:
            if isinstance(res, Exception):
                text = describe_error(key, res)
                if text and text not in alerts:
                    alerts.append(text)
                continue
            group = by_key.get(res.group)
            if group is None:
                continue
            if res.meta.get("already_present"):
                continue
            try:
                receipt_key = None
                if notification_day:
                    receipt_key = (f"{notification_day}:{cfg.admin_id}:{res.group}:"
                                   f"{res.meta.get('vk_post_id')}:{report_text(res, group, tz, dry_run)}")
                await send_report(bot, cfg.admin_id, res, group, tz=tz, dry_run=dry_run,
                                  receipt_key=receipt_key)
            except Exception:
                log.exception("не удалось отправить отчёт %s", key)
        disk = disk_alert()
        if disk:
            alerts.append(disk)
        for text in alerts:
            key = f"{notification_day}:{cfg.admin_id}:alert:{text}" if notification_day else None
            await send_once(key, lambda text=text: send_alert(bot, cfg.admin_id, text))


def send_text_sync(cfg: TelegramConfig, text: str, *, receipt_key: str | None = None) -> bool:
    """Одно текстовое сообщение админу (итоги прогона, алерты). False, если не вышло."""

    async def _send() -> None:
        async with Bot(cfg.token) as bot:
            key = f"{cfg.admin_id}:{receipt_key}" if receipt_key else None
            await send_once(key, lambda: send_alert(bot, cfg.admin_id, text))

    try:
        asyncio.run(_send())
        return True
    except Exception:
        log.exception("Telegram-сообщение не отправлено")
        return False


def notify_results_sync(*args, **kwargs) -> bool:
    """Обёртка для CLI. Возвращает False и пишет в лог, если отправить не вышло."""
    try:
        asyncio.run(notify_results(*args, **kwargs))
        return True
    except Exception:
        log.exception("Telegram-уведомление не отправлено")
        return False
