import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import GroupConfig, load_settings
from app.llm import factory
from app.llm.base import LLMAuthError
from app.pipeline.models import NothingToPost, Post
from app.tg import bot as tgbot
from app.tg import notify, state
from app.tg.notify import TelegramConfig, TelegramNotConfigured
from app.vk.errors import VKAuthError

ADMIN = 111
GROUP = GroupConfig(key="humor", id=555, title="Юмор", topic="шутки", kind="humor", slots=["12:00"])


def make_update(user_id=ADMIN, text="/x"):
    msg = SimpleNamespace(reply_text=AsyncMock(), text=text, caption=None)
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id), message=msg,
                           effective_chat=SimpleNamespace(id=user_id), callback_query=None)


def make_context(args=None, **bot_data):
    return SimpleNamespace(args=args or [], bot_data={"admin_id": ADMIN, **bot_data}, bot=AsyncMock())


def make_query(data, user_id=ADMIN):
    msg = SimpleNamespace(text="Текст поста", caption=None, reply_text=AsyncMock())
    q = SimpleNamespace(data=data, message=msg, answer=AsyncMock(), edit_message_text=AsyncMock(),
                        edit_message_reply_markup=AsyncMock())
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id), callback_query=q,
                           effective_chat=SimpleNamespace(id=user_id)), q


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(tgbot, "OVERRIDE_PATH", tmp_path / "ov.json")
    monkeypatch.setattr(tgbot, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(tgbot, "load_groups", lambda: [GROUP])
    s = load_settings()
    s.paths.db = str(tmp_path / "app.db")
    monkeypatch.setattr(tgbot, "load_settings", lambda: s)
    monkeypatch.setattr("app.tg.actions.ROOT", tmp_path)
    return tmp_path


# ---- права ----
def test_stranger_gets_no_reply(isolated):
    upd, ctx = make_update(user_id=999), make_context()
    for handler in (tgbot.cmd_start, tgbot.cmd_status, tgbot.cmd_pause, tgbot.cmd_provider):
        asyncio.run(handler(upd, ctx))
    upd.message.reply_text.assert_not_called()
    assert not state.is_paused(isolated / "state.json")
    assert not (isolated / "ov.json").exists()


def test_stranger_cannot_press_buttons():
    vk = MagicMock()
    upd, q = make_query("del:humor:7", user_id=999)
    asyncio.run(tgbot.on_button(upd, make_context(vk_factory=lambda: vk)))
    vk.delete_post.assert_not_called()
    q.answer.assert_not_called()


def test_admin_answers():
    upd = make_update()
    asyncio.run(tgbot.cmd_help(upd, make_context()))
    upd.message.reply_text.assert_awaited_once()


# ---- /provider, /pause ----
def test_provider_writes_override(isolated):
    upd = make_update()
    asyncio.run(tgbot.cmd_provider(upd, make_context(["codex"])))
    assert json.loads((isolated / "ov.json").read_text()) == {"provider": "codex"}
    # то же самое читает фабрика ИИ
    assert factory.read_override(isolated / "ov.json") == {"provider": "codex"}
    asyncio.run(tgbot.cmd_provider(upd, make_context(["bogus"])))
    assert json.loads((isolated / "ov.json").read_text()) == {"provider": "codex"}
    asyncio.run(tgbot.cmd_provider(upd, make_context(["auto"])))
    assert not (isolated / "ov.json").exists()


def test_provider_without_args_shows_current(isolated):
    upd = make_update()
    asyncio.run(tgbot.cmd_provider(upd, make_context()))
    assert load_settings().llm.provider in upd.message.reply_text.await_args.args[0]


def test_pause_resume(isolated):
    path = isolated / "state.json"
    asyncio.run(tgbot.cmd_pause(make_update(), make_context()))
    assert state.is_paused(path)
    asyncio.run(tgbot.cmd_resume(make_update(), make_context()))
    assert not state.is_paused(path)


def test_status_lists_scheduled(isolated):
    vk = MagicMock()
    soon = int(datetime.now(UTC).timestamp()) + 3600
    vk.list_scheduled.return_value = [{"id": 1, "date": soon}, {"id": 2, "date": soon + 10 * 86400}]
    upd = make_update()
    asyncio.run(tgbot.cmd_status(upd, make_context(vk_factory=lambda: vk)))
    text = upd.message.reply_text.await_args.args[0]
    assert "humor: 1" in text and "Провайдер ИИ" in text


# ---- кнопки ----
def test_delete_button_calls_delete_post_and_updates_db(isolated):
    from app.db import get_post_by_vk, init_db, save_post

    db = isolated / "app.db"
    init_db(db)
    save_post(db, "humor", "Шутка", None, 7, 1_800_000_000)
    vk = MagicMock()
    upd, q = make_query("del:humor:7")
    asyncio.run(tgbot.on_button(upd, make_context(vk_factory=lambda: vk)))
    vk.delete_post.assert_called_once_with(555, 7)
    assert get_post_by_vk(db, "humor", 7)["status"] == "deleted"
    assert "Удалён" in q.edit_message_text.await_args.args[0]


def test_delete_vk_error_is_reported(isolated):
    vk = MagicMock()
    vk.delete_post.side_effect = VKAuthError("bad", 5)
    upd, q = make_query("del:humor:7")
    asyncio.run(tgbot.on_button(upd, make_context(vk_factory=lambda: vk)))
    assert "VK токен" in q.message.reply_text.await_args.args[0]
    q.edit_message_text.assert_not_called()


def test_regenerate_button_sends_new_report(isolated, monkeypatch):
    new = Post(group="humor", text="Новый", status="scheduled", meta={"vk_post_id": 8},
               publish_date=datetime(2026, 11, 4, 9, 0, tzinfo=UTC))
    sent = AsyncMock()
    monkeypatch.setattr(tgbot, "send_report", sent)
    regen = MagicMock(return_value=new)
    upd, _ = make_query("rg:humor:7")
    ctx = make_context(vk_factory=lambda: MagicMock(), regenerate=regen)
    asyncio.run(tgbot.on_button(upd, ctx))
    regen.assert_called_once()
    assert sent.await_args.args[2] is new


def test_regenerate_failure_keeps_old(isolated):
    upd, q = make_query("rg:humor:7")
    ctx = make_context(vk_factory=lambda: MagicMock(), regenerate=MagicMock(side_effect=NothingToPost("x")))
    asyncio.run(tgbot.on_button(upd, ctx))
    assert "Старый пост остался" in q.message.reply_text.await_args.args[0]


# ---- форматирование ----
def make_post(**kw):
    base = {"group": "humor", "text": "Привет, мир! #юмор", "status": "scheduled",
            "meta": {"vk_post_id": 42}, "publish_date": datetime(2026, 11, 4, 9, 30, tzinfo=UTC)}
    return Post(**{**base, **kw})


def test_report_text_format():
    text = notify.report_text(make_post(), GROUP, "Europe/Moscow")
    assert "Юмор (humor)" in text
    assert "04.11.2026 12:30" in text  # UTC+3
    assert "в отложке" in text and "Привет, мир!" in text


def test_report_text_truncated():
    text = notify.report_text(make_post(text="я" * 9000), GROUP)
    assert len(text) < 4096 and text.endswith("…")


def test_dry_run_header_and_no_keyboard():
    assert "черновик" in notify.report_text(make_post(status="draft"), GROUP, dry_run=True)
    assert notify.report_keyboard(make_post(status="draft", meta={}), GROUP) is None
    kb = notify.report_keyboard(make_post(), GROUP)
    data = [b.callback_data for b in kb.inline_keyboard[0]]
    assert data == ["del:humor:42", "rg:humor:42"]
    assert notify.parse_callback("rg:humor:42") == ("rg", "humor", 42)
    assert notify.parse_callback("evil") is None


def test_send_report_photo_then_text_with_buttons(tmp_path):
    img = tmp_path / "i.png"
    img.write_bytes(b"png")
    bot = AsyncMock()
    asyncio.run(notify.send_report(bot, ADMIN, make_post(image_path=img), GROUP))
    bot.send_photo.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["reply_markup"] is not None
    bot.reset_mock()
    asyncio.run(notify.send_report(bot, ADMIN, make_post(image_path=img), GROUP, dry_run=True))
    assert bot.send_message.await_args.kwargs["reply_markup"] is None


def test_scheduled_notifications_survive_restart_and_partial_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tg.receipts.RECEIPTS_DIR", tmp_path / "receipts")
    img = tmp_path / "image.png"
    img.write_bytes(b"image")
    post = make_post(image_path=img)
    bot = AsyncMock()
    bot.send_message.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(notify.send_report(bot, ADMIN, post, GROUP, receipt_key="day:post42"))
    # Новый экземпляр бота и новый event loop, но фото уже доставлено.
    restarted = AsyncMock()
    asyncio.run(notify.send_report(restarted, ADMIN, post, GROUP, receipt_key="day:post42"))
    restarted.send_photo.assert_not_awaited()
    restarted.send_message.assert_awaited_once()
    restarted.reset_mock()
    asyncio.run(notify.send_report(restarted, ADMIN, post, GROUP, receipt_key="day:post42"))
    restarted.send_photo.assert_not_awaited()
    restarted.send_message.assert_not_awaited()
    # Новый пост получит свой отчёт.
    asyncio.run(notify.send_report(restarted, ADMIN, post, GROUP, receipt_key="day:post43"))
    restarted.send_photo.assert_awaited_once()
    restarted.send_message.assert_awaited_once()


def test_repeated_summary_sends_once_but_changed_state_sends(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tg.receipts.RECEIPTS_DIR", tmp_path / "receipts")
    bot = AsyncMock()
    bot.__aenter__.return_value = bot
    monkeypatch.setattr(notify, "Bot", lambda token: bot)
    cfg = TelegramConfig("test", ADMIN)
    assert notify.send_text_sync(cfg, "за 5 мин: 6 готовы", receipt_key="day:6")
    assert notify.send_text_sync(cfg, "за 1 мин: 6 готовы", receipt_key="day:6")
    assert bot.send_message.await_count == 1
    assert notify.send_text_sync(cfg, "7 готовы", receipt_key="day:7")
    assert bot.send_message.await_count == 2


def test_notification_results_deduplicate_reports_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tg.receipts.RECEIPTS_DIR", tmp_path / "receipts")
    bot = AsyncMock()
    bot.__aenter__.return_value = bot
    monkeypatch.setattr(notify, "Bot", lambda token: bot)
    monkeypatch.setattr(notify, "disk_alert", lambda: None)
    args = (TelegramConfig("test", ADMIN), [("humor", make_post()),
            ("other", RuntimeError("offline"))], [GROUP])
    for _ in range(2):
        asyncio.run(notify.notify_results(*args, dry_run=False, notification_day="2026-12-02"))
    assert bot.send_message.await_count == 2  # один пост и одна ошибка
    asyncio.run(notify.notify_results(*args, dry_run=False, notification_day="2026-12-03"))
    assert bot.send_message.await_count == 4


# ---- алерты, конфиг ----
def test_describe_error():
    assert "codex login" in notify.describe_error("g", LLMAuthError("x"))
    assert "VK токен" in notify.describe_error("g", VKAuthError("x", 5))
    assert "Диск" in notify.describe_error("g", OSError(28, "No space"))
    assert notify.describe_error("g", NothingToPost("x")) is None


def test_config_errors(monkeypatch):
    monkeypatch.setattr(notify, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(TelegramNotConfigured, match="SETUP_TELEGRAM"):
        TelegramConfig.from_env()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:abc")
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", "me")
    with pytest.raises(TelegramNotConfigured, match="ADMIN_ID"):
        TelegramConfig.from_env()
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", "42")
    assert TelegramConfig.from_env() == TelegramConfig("1:abc", 42)


def test_disk_alert(tmp_path):
    assert notify.disk_alert(tmp_path, min_free_gb=10**9) is not None
    assert notify.disk_alert(tmp_path, min_free_gb=0) is None


def test_plan_day_respects_pause(tmp_path, monkeypatch, capsys):
    from app.main import main

    monkeypatch.setattr("app.tg.state.STATE_PATH", tmp_path / "s.json")
    monkeypatch.setattr(state, "is_paused", lambda path=None: True)
    monkeypatch.setattr("app.main.load_dotenv", lambda *a, **k: None)
    assert main(["plan-day"]) == 0
    assert "паузе" in capsys.readouterr().out
