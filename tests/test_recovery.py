"""Сетевые сбои, перезапуск и отсутствие повторных публикаций."""
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from PIL import Image

from app.config import GroupConfig, Settings
from app.integrations.lidfly import LidFlyClient, LidFlyError
from app.pipeline.models import Post
from app.vk.lidfly_publisher import LidFlyPublisher
from app.vk.publisher import PublisherError


def group():
    return GroupConfig(key="cards", id=123, title="C", topic="T", kind="cards", slots=["08:00"])


class FakeClient:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.mark.parametrize("ambiguous", [False, True])
def test_lost_write_recovers_after_slot_without_second_write(monkeypatch, tmp_path, ambiguous):
    import app.vk.lidfly_publisher as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    publisher = LidFlyPublisher()
    monkeypatch.setattr(publisher, "_client", FakeClient)
    monkeypatch.setattr(publisher, "_scope", lambda *a: {"connection_id": "ours", "group_id": 123})
    monkeypatch.setattr(publisher, "_verify", lambda c, result: result)
    when = datetime.now(UTC) + timedelta(minutes=10)
    remote, writes = [], []

    def write(c, name, args):
        writes.append(args.copy())
        remote.append({"post_id": 55, "text": args["message"], "date": args["publish_date"], "attachments": []})
        if ambiguous:
            return {"outcome": "ambiguous", "operation_id": "op"}
        raise LidFlyError("response lost")

    # Сразу после записи чтение тоже недоступно.
    monkeypatch.setattr(publisher, "_write", write)
    monkeypatch.setattr(publisher, "_read", lambda *a: (_ for _ in ()).throw(LidFlyError("offline")))
    with pytest.raises(LidFlyError):
        publisher.schedule_post(123, "text", publish_date=when)
    class Clock:
        @staticmethod
        def now(tz):
            return when + timedelta(hours=1)
    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(publisher, "_read", lambda c, name, args: {"complete": True,
        "posts": remote if args["filter"] == "published" else []})
    assert publisher.schedule_post(123, "text", publish_date=when) == 55
    assert publisher.schedule_post(123, "text", publish_date=when) == 55
    assert len(writes) == 1


def test_missing_response_reuses_exact_request_key_and_upload_ids(monkeypatch, tmp_path):
    monkeypatch.setattr("app.vk.lidfly_publisher.ROOT", tmp_path)
    publisher = LidFlyPublisher()
    monkeypatch.setattr(publisher, "_client", FakeClient)
    monkeypatch.setattr(publisher, "_scope", lambda *a: {"connection_id": "ours", "group_id": 123})
    monkeypatch.setattr(publisher, "_read", lambda *a: {"complete": True, "posts": []})
    calls = []
    def write(c, name, args):
        calls.append(json.dumps(args, sort_keys=True))
        if len(calls) == 1:
            raise LidFlyError("timeout before response")
        return {"outcome": "confirmed_success", "provider_object_ids": ["-123_9"]}
    monkeypatch.setattr(publisher, "_write", write)
    when = datetime.now(UTC) + timedelta(minutes=10)
    with pytest.raises(LidFlyError):
        publisher.schedule_post(123, "same", publish_date=when)
    assert publisher.schedule_post(123, "same", publish_date=when) == 9
    assert len(calls) == 2 and calls[0] == calls[1]


def test_ambiguous_absent_never_reposts(monkeypatch, tmp_path):
    monkeypatch.setattr("app.vk.lidfly_publisher.ROOT", tmp_path)
    publisher = LidFlyPublisher()
    monkeypatch.setattr(publisher, "_client", FakeClient)
    monkeypatch.setattr(publisher, "_scope", lambda *a: {"connection_id": "ours", "group_id": 123})
    monkeypatch.setattr(publisher, "_verify", lambda c, r: r)
    monkeypatch.setattr(publisher, "_read", lambda *a: {"complete": True, "posts": []})
    writes = []
    def write(c, name, args):
        writes.append(args)
        return {"outcome": "ambiguous", "operation_id": "op"}
    monkeypatch.setattr(publisher, "_write", write)
    when = datetime.now(UTC) + timedelta(minutes=10)
    for _ in range(3):
        with pytest.raises(PublisherError, match="пока не подтверждён"):
            publisher.schedule_post(123, "same", publish_date=when)
    assert len(writes) == 1


def test_daily_retry_resumes_saved_post_without_regeneration(monkeypatch, tmp_path):
    from app.pipeline import recovery, run
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(LidFlyPublisher, "list_day", lambda *a: [])
    builds, writes = [], []
    def build(g, **kw):
        builds.append(g.key)
        return Post(group=g.key, text="saved text")
    monkeypatch.setattr(run, "build_post", build)
    def schedule(self, gid, text, paths, when):
        writes.append((text, when))
        if len(writes) == 1:
            raise LidFlyError("offline")
        return 99
    monkeypatch.setattr(LidFlyPublisher, "schedule_post", schedule)
    args = {"groups": [group()], "settings": Settings(publisher="lidfly"),
        "now": datetime(2026, 11, 30, 2, 30, tzinfo=UTC), "images": object(), "llm_factory": lambda g: None}
    assert isinstance(recovery.plan_scheduled(**args)[0][1], LidFlyError)
    assert recovery.plan_scheduled(**args)[0][1].status == "scheduled"
    assert recovery.plan_scheduled(**args)[0][1].status == "scheduled"
    assert len(builds) == 1 and len(writes) == 2 and writes[0] == writes[1]


def test_daily_retry_skips_published_slot_and_catches_up_today(monkeypatch, tmp_path):
    from app.pipeline import recovery, run
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(LidFlyPublisher, "list_day", lambda *a: [])
    monkeypatch.setattr(run, "build_post", lambda g, **kw: Post(group=g.key, text="late"))
    calls = []
    def schedule(self, gid, text, paths, when):
        calls.append(when)
        return 19
    monkeypatch.setattr(LidFlyPublisher, "schedule_post", schedule)
    args = {"groups": [group()], "settings": Settings(publisher="lidfly"), "now": now,
                "images": object(), "llm_factory": lambda g: None}
    post = recovery.plan_scheduled(**args)[0][1]
    assert post.publish_date == now + timedelta(minutes=10)
    # Удаляем только checkpoint теста: локальная БД всё равно защищает прошедший слот.
    (tmp_path / "out/2026-11-30/scheduled/cards/post.json").unlink()
    assert recovery.plan_scheduled(**args)[0][1].status == "scheduled"
    assert len(calls) == 1


def test_image_timeout_keeps_checked_text_for_next_attempt(monkeypatch, tmp_path):
    from app.images.mflux_local import ImageError
    from app.pipeline import run
    monkeypatch.setattr(run, "ROOT", tmp_path)
    calls = []
    def write(*args, **kwargs):
        calls.append("text")
        return {"title": "", "text": "hello", "image_prompt": "cat", "overlay_text": "hi"}, {"ok": True}
    monkeypatch.setattr(run, "write_checked", write)
    def make(*args):
        if len(calls) == 1:
            calls.append("image failed")
            raise ImageError("timeout")
        p = tmp_path / "image.png"
        Image.new("RGB", (512, 512)).save(p)
        return p, {}
    monkeypatch.setattr(run, "make_image", make)
    args = {"llm": None, "images": None, "settings": Settings(), "out_dir": tmp_path / "job", "resume": True}
    with pytest.raises(ImageError):
        run.build_post(group(), **args)
    post = run.build_post(group(), **args)
    assert post.text == "hello" and calls == ["text", "image failed"]


@pytest.mark.parametrize("write", [False, True])
def test_http_503_retried_only_for_reads(monkeypatch, write):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(503)
    monkeypatch.setattr("app.integrations.lidfly.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = LidFlyClient("test", client=http, allow_writes=True)
        with pytest.raises(LidFlyError):
            client.call("call_write_tool" if write else "get_provider_context",
                        {"tool_name": "vk_social_create_post"} if write else {})
    assert len(calls) == (1 if write else 3)


def test_empty_sources_remain_retryable_not_completed_day(monkeypatch, tmp_path):
    from app.pipeline import recovery, run
    from app.pipeline.models import NothingToPost
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(LidFlyPublisher, "list_day", lambda *a: [])
    def fail(*a, **kw):
        raise NothingToPost("RSS timed out")
    monkeypatch.setattr(run, "build_post", fail)
    result = recovery.plan_scheduled(groups=[group()], settings=Settings(publisher="lidfly"),
        now=datetime(2026, 11, 30, 2, 30, tzinfo=UTC), images=object(), llm_factory=lambda g: None)[0][1]
    assert isinstance(result, NothingToPost)


def test_incomplete_remote_read_blocks_generation(monkeypatch, tmp_path):
    from app.pipeline import recovery, run
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    def fail(*a):
        raise PublisherError("incomplete read")
    monkeypatch.setattr(LidFlyPublisher, "list_day", fail)
    monkeypatch.setattr(run, "build_post", lambda *a, **kw: pytest.fail("must not generate"))
    result = recovery.plan_scheduled(groups=[group()], settings=Settings(publisher="lidfly"),
        now=datetime(2026, 11, 30, 2, 30, tzinfo=UTC))[0][1]
    assert isinstance(result, PublisherError)


def test_database_recording_same_vk_post_is_idempotent(tmp_path):
    from app.db import init_db, planned_dates, save_post
    db = tmp_path / "db"
    init_db(db)
    one = save_post(db, "cards", "", vk_post_id=5, publish_date=123)
    two = save_post(db, "cards", "", vk_post_id=5, publish_date=123)
    assert one == two and planned_dates(db, "cards") == [123]
