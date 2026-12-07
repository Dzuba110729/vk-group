import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.config import BrowserSettings, GroupConfig, Settings
from app.db import init_db, queue_pending
from app.vk import outbox
from app.vk.browser_publisher import BrowserPublisher, parse_post_id
from app.vk.publisher import (
    BrowserUnavailable,
    NeedsHuman,
    Publisher,
    PublisherError,
    RunBudgetExceeded,
    get_publisher,
)

NOW = datetime.now(UTC).replace(microsecond=0)
WHEN = NOW + timedelta(hours=3)


def reply(**over):
    base = {"ok": True, "post_url_or_id": "https://vk.ru/wall-1_77", "scheduled_for": "04.11.2026 15:00",
            "error": "", "needs_human": False, "chrome_unavailable": False}
    base.update(over)
    return subprocess.CompletedProcess([], 0, json.dumps({"structured_output": base, "is_error": False}), "")


class FakeRun:
    def __init__(self, *replies):
        self.replies, self.cmds = list(replies), []

    def __call__(self, cmd, **kw):
        self.cmds.append(cmd)
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return r


def make(run, chrome=True, **cfg):
    sleeps: list[float] = []
    pub = BrowserPublisher(BrowserSettings(**cfg), runner=run, sleep=sleeps.append,
                           chrome_running=lambda: chrome)
    return pub, sleeps


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "i.png"
    p.write_bytes(b"x")
    return p


def test_parse_post_id():
    assert parse_post_id("https://vk.ru/wall-1_77") == 77
    assert parse_post_id("77") == 0
    assert parse_post_id("") == 0


def test_success_prompt_and_flags(img):
    run = FakeRun(reply())
    pub, _ = make(run)
    assert pub.schedule_post(123456789, "Привет", [img], WHEN, now=NOW) == 77
    cmd = run.cmds[0]
    assert "--chrome" in cmd and "-p" in cmd and "mcp__claude-in-chrome__*" in cmd
    prompt = cmd[cmd.index("-p") + 1]
    assert "club123456789" in prompt and str(img) in prompt and "Привет" in prompt
    assert "не робот" in prompt and "needs_human" in prompt
    assert f"{WHEN.astimezone(ZoneInfo('Europe/Moscow')):%d.%m.%Y %H:%M}" in prompt
    assert isinstance(pub, Publisher)


def test_needs_human_blocks_further_launches(img):
    run = FakeRun(reply(ok=False, needs_human=True, error="challenge"))
    pub, _ = make(run)
    with pytest.raises(NeedsHuman):
        pub.schedule_post(1, "a", [img], WHEN, now=NOW)
    with pytest.raises(NeedsHuman):
        pub.schedule_post(1, "b", [img], WHEN, now=NOW)
    assert len(run.cmds) == 1  # второй раз браузер не трогаем


def test_chrome_not_running_no_launch(img):
    run = FakeRun(reply())
    pub, _ = make(run, chrome=False)
    with pytest.raises(BrowserUnavailable):
        pub.schedule_post(1, "a", [img], WHEN, now=NOW)
    assert not run.cmds


def test_extension_missing_reported_by_claude(img):
    pub, _ = make(FakeRun(reply(ok=False, chrome_unavailable=True, error="нет расширения")))
    with pytest.raises(BrowserUnavailable):
        pub.schedule_post(1, "a", [img], WHEN, now=NOW)


def test_pause_between_posts_and_budget(img):
    pub, sleeps = make(FakeRun(reply()), max_posts_per_run=2)
    pub.schedule_post(1, "a", [img], WHEN, now=NOW)
    pub.schedule_post(1, "b", [img], WHEN, now=NOW)
    assert len(sleeps) == 1 and 20 <= sleeps[0] <= 60
    with pytest.raises(RunBudgetExceeded):
        pub.schedule_post(1, "c", [img], WHEN, now=NOW)


def test_cli_failure_is_retried_once(img):
    run = FakeRun(subprocess.CompletedProcess([], 1, "", "boom"), reply())
    pub, sleeps = make(run)
    assert pub.schedule_post(1, "a", [img], WHEN, now=NOW) == 77
    assert len(run.cmds) == 2 and sleeps  # пауза перед повтором


def test_not_ok_raises(img):
    pub, _ = make(FakeRun(reply(ok=False, error="нет в Отложенных")))
    with pytest.raises(PublisherError, match="Отложенных"):
        pub.schedule_post(1, "a", [img], WHEN, now=NOW)


def test_list_scheduled():
    data = {"ok": True, "error": "", "needs_human": False, "chrome_unavailable": False,
            "items": [{"id": "wall-1_5", "scheduled_for": "04.11.2026 15:00", "text_start": "abc"}]}
    run = FakeRun(subprocess.CompletedProcess([], 0, json.dumps({"structured_output": data}), ""))
    pub, _ = make(run)
    item = pub.list_scheduled(1)[0]
    assert item["id"] == 5 and item["text"] == "abc" and item["date"] > 0


def test_factory(monkeypatch):
    assert get_publisher(Settings()).name == "browser"
    monkeypatch.delenv("VK_USER_TOKEN", raising=False)
    with pytest.raises(Exception, match="VK_USER_TOKEN"):
        get_publisher(Settings(publisher="api"))
    monkeypatch.setenv("VK_USER_TOKEN", "t")
    assert get_publisher(Settings(publisher="api")).name == "api"


# ---- очередь ----
GROUP = GroupConfig(key="humor", id=-123456789, title="H", topic="t", kind="humor", slots=["12:00"])


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "a.db"
    init_db(p)
    return p


def test_submit_success_then_duplicate_not_republished(db, img):
    run = FakeRun(reply())
    pub, _ = make(run)
    s = Settings()
    a = outbox.submit(db, GROUP, "текст", img, WHEN, pub, s, NOW)
    b = outbox.submit(db, GROUP, "текст", img, WHEN, pub, s, NOW)
    assert a.state == "scheduled" and a.vk_post_id == 77
    assert b.state == "scheduled" and len(run.cmds) == 1  # дубль — без запуска браузера


def test_needs_human_keeps_in_queue_then_retry_succeeds(db, img):
    s = Settings()
    pub, _ = make(FakeRun(reply(ok=False, needs_human=True, error="robot")))
    out = outbox.submit(db, GROUP, "текст", img, WHEN, pub, s, NOW)
    assert out.state == "pending" and out.kind == "needs_human"
    assert len(queue_pending(db)) == 1
    run = FakeRun(reply())
    pub2, _ = make(run)
    rep = outbox.retry_pending(db, pub2, s, [GROUP], NOW)
    assert rep.done == 1 and not queue_pending(db)
    # ещё один повтор ничего не публикует
    assert outbox.retry_pending(db, pub2, s, [GROUP], NOW).done == 0 and len(run.cmds) == 1


def test_retry_stops_on_human_and_reports(db, img):
    s = Settings()
    for t in ("a", "b"):
        outbox.submit(db, GROUP, t, img, WHEN, make(FakeRun(reply()), chrome=False)[0], s, NOW)
    run = FakeRun(reply(ok=False, needs_human=True, error="robot"))
    rep = outbox.retry_pending(db, make(run)[0], s, [GROUP], NOW)
    assert rep.pending == 2 and rep.kind == "needs_human" and len(run.cmds) == 1
    assert "/retry" in rep.text()


def test_expired_slot_not_published(db, img):
    s = Settings()
    outbox.submit(db, GROUP, "a", img, WHEN, make(FakeRun(reply()), chrome=False)[0], s, NOW)
    run = FakeRun(reply())
    rep = outbox.retry_pending(db, make(run)[0], s, [GROUP], WHEN + timedelta(hours=1))
    assert rep.expired == 1 and not run.cmds


def test_publish_in_pipeline_sets_pending_status(db, img, monkeypatch, tmp_path):
    from app.pipeline import run as prun
    from app.pipeline.models import Post

    monkeypatch.setattr(prun, "ROOT", tmp_path)
    s = Settings()
    pub, _ = make(FakeRun(reply(ok=False, needs_human=True, error="robot")))
    post = Post(group="humor", text="t", image_path=Path(img), publish_date=WHEN)
    prun.publish(post, GROUP, s, pub)
    assert post.status == "pending_browser" and post.meta["pending_kind"] == "needs_human"
