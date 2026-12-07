"""Регрессии переноса: новые провайдеры, экспорт без публикации, слоты и MCP."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image

from app.config import GroupConfig, ImageSettings, Settings
from app.images.codex_images import CodexImages
from app.images.mflux_local import ImageError, generate_with_text_check
from app.images.textcheck import CodexTextChecker
from app.integrations.lidfly import LidFlyClient, LidFlyError
from app.llm.codex_cli import CodexCLI
from app.llm.schemas import build_post_prompt
from app.pipeline.models import Post
from app.runtime import build_summary
from app.vk.publisher import PublisherError, get_publisher


def test_codex_receives_rules_without_project_access(monkeypatch, tmp_path):
    monkeypatch.setenv("LIDFLY_API_KEY", "private-test-token")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "private-bot-token")
    (tmp_path / "CLAUDE.md").write_text("Не выдумывай факты")
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        Path(cmd[cmd.index("-o") + 1]).write_text('{"ok":true}')
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert CodexCLI(cwd=tmp_path).generate_json("Проверка", {}) == {"ok": True}
    assert "Не выдумывай факты" in seen["input"]
    assert "--ephemeral" in seen["cmd"] and "--ignore-user-config" in seen["cmd"]
    assert seen["cwd"] != tmp_path and seen["cmd"][-1] == "-"
    assert "LIDFLY_API_KEY" not in seen["env"] and "TELEGRAM_BOT_TOKEN" not in seen["env"]
    assert "private-test-token" not in seen["input"]
    assert "shell_tool" in seen["cmd"]


def image_reply(cmd, kw):
    # Путь — JSON-строка в инструкции после 'copy ... into'.
    import re

    target = Path(json.loads(re.search(r'into ("[^"\n]+")', kw["input"]).group(1)))
    Image.new("RGB", (512, 512), "skyblue").save(target)
    Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"image_path": str(target)}))
    return subprocess.CompletedProcess(cmd, 0, "", "")


def test_codex_images_installs_no_local_model_and_preserves_old_on_failure(monkeypatch, tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"old image")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "failed"))
    with pytest.raises(ImageError):
        CodexImages(ImageSettings()).generate("cat", image)
    assert image.read_bytes() == b"old image" and not list(tmp_path.glob(".imagegen-*.png"))


def test_codex_images_accepts_real_new_png(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: image_reply(cmd, kw))
    p = CodexImages(ImageSettings()).generate("cat", tmp_path / "image.png")
    with Image.open(p) as image:
        assert image.size == (512, 512) and image.format == "PNG"


def test_codex_images_rejects_claimed_file_without_generation(monkeypatch, tmp_path):
    old = tmp_path / "old.png"
    Image.new("RGB", (512, 512)).save(old)

    def run(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"image_path": str(old)}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ImageError, match="новый файл"):
        CodexImages(ImageSettings()).generate("cat", tmp_path / "new.png")
    assert not (tmp_path / "new.png").exists()


def test_codex_vision_passes_image_and_checks_boolean(monkeypatch, tmp_path):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_text('{"has_text":false,"seen":""}')
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert CodexTextChecker()(tmp_path / "image.png") is False
    assert str(tmp_path / "image.png") in calls[0] and "--image" in calls[0]


def test_strict_image_check_never_accepts_unchecked_last_image(tmp_path):
    class Images:
        def generate(self, prompt, path):
            return path

    checks = []

    def checker(path):
        checks.append(path)
        return True

    with pytest.raises(ImageError, match="последнем"):
        generate_with_text_check(Images(), "p", tmp_path / "i.png", checker, retries=2, strict=True)
    assert len(checks) == 3


def test_cards_receive_calendar_idea_not_empty_news():
    group = GroupConfig(key="cards", title="Открытки", topic="пожелания", kind="cards", slots=["08:00"])
    prompt = build_post_prompt(group, {"idea": "День матери. Тёплое поздравление"})
    assert "Тема/повод: День матери" in prompt and "ИСТОЧНИК" not in prompt


def test_humor_checker_does_not_demand_news_facts_or_emoji():
    from app.llm.schemas import check_post

    class LLM:
        def generate_json(self, prompt, schema):
            assert "эмодзи, заголовок и точный формат" in prompt
            assert "Сверь факты поста" not in prompt
            return {"ok": True, "issues": []}

    assert check_post({"title": "", "text": "Шутка"}, {"idea": "про котов"},
                      llm=LLM(), kind="humor")["ok"]


def test_export_mode_cannot_construct_live_publisher():
    with pytest.raises(PublisherError, match="отключена"):
        get_publisher(Settings(publisher="export"))


def test_pending_and_expired_are_not_counted_as_scheduled():
    text = build_summary([
        ("a", Post(group="a", text="x", status="pending_browser")),
        ("b", Post(group="b", text="x", status="expired")),
        ("c", Post(group="c", text="x", status="scheduled")),
    ], dry_run=False, elapsed=1)
    assert "Запланировано: 1 из 3" in text and "Ожидают отправки: 1" in text and "b: expired" in text


def test_export_slots_are_reserved_and_artifacts_never_overwritten(monkeypatch, tmp_path):
    from app.db import planned_dates
    from app.pipeline import run
    from app.pipeline.models import Post

    monkeypatch.setattr(run, "ROOT", tmp_path)
    when = datetime(2026, 11, 11, 2, 0, tzinfo=UTC)
    group = GroupConfig(key="cards", id=5, title="Открытки", topic="тема", kind="cards", slots=["08:00", "18:00"])

    def build(group, **kw):
        p = kw["out_dir"] / "image.png"
        p.parent.mkdir(parents=True)
        Image.new("RGB", (512, 512), "red").save(p)
        return Post(group=group.key, text="Тёплое пожелание", image_path=p)

    monkeypatch.setattr(run, "build_post", build)
    settings = Settings(publisher="export")
    args = {"dry_run": False, "groups": [group], "settings": settings, "images": object(),
            "llm_factory": lambda g: None, "out_root": tmp_path / "out", "now": when}
    one = run.plan_day(**args)[0][1]
    original = one.image_path.read_bytes()
    two = run.plan_day(**args)[0][1]
    assert one.status == two.status == "ready"
    assert one.image_path != two.image_path and one.image_path.read_bytes() == original
    assert abs(two.publish_date - one.publish_date) > timedelta(minutes=20)
    assert len(planned_dates(tmp_path / "data/app.db", "cards")) == 2
    manifest = json.loads((two.image_path.parent.parent / "lidfly-content.json").read_text())
    assert manifest["published"] is False and manifest["posts"][0]["vk_group_id"] == 5


def test_slot_is_calculated_after_slow_generation(monkeypatch, tmp_path):
    from app.pipeline import run

    clock = [datetime(2026, 11, 11, 4, 50, tzinfo=UTC)]  # 07:50 MSK

    class Clock:
        @staticmethod
        def now(tz):
            return clock[0]

    def build(group, **kw):
        clock[0] = datetime(2026, 11, 11, 5, 20, tzinfo=UTC)  # утренний слот уже прошёл
        kw["out_dir"].mkdir(parents=True)
        return Post(group=group.key, text="x")

    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "datetime", Clock)
    monkeypatch.setattr(run, "build_post", build)
    g = GroupConfig(key="cards", id=5, title="C", topic="T", kind="cards", slots=["08:00", "18:00"])
    result = run.plan_day(dry_run=False, groups=[g], settings=Settings(publisher="export"),
                          images=object(), llm_factory=lambda g: None)[0][1]
    assert result.publish_date > clock[0] and result.publish_date.hour >= 17


def mcp_transport(requests, *, fail=False, sse=False):
    def handle(request):
        body = json.loads(request.content)
        requests.append((request, body))
        if fail:
            return httpx.Response(401, json={"error": "unauthorized"})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        result = {"protocolVersion": "2025-03-26"} if body["method"] == "initialize" else {
            "tools": [{"name": "call_tool"}, {"name": "call_write_tool"}]}
        data = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if sse:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="event: message\ndata: " + json.dumps(data) + "\n\n")
        return httpx.Response(200, headers={"mcp-session-id": "test-session"}, json=data)
    return httpx.MockTransport(handle)


@pytest.mark.parametrize("sse", [False, True])
def test_lidfly_transport_session_and_write_filter(sse):
    requests = []
    with (httpx.Client(transport=mcp_transport(requests, sse=sse)) as http,
          LidFlyClient("test-secret", client=http) as client):
        assert client.list_tools() == {"tools": [{"name": "call_tool"}]}
        with pytest.raises(LidFlyError, match="отключены"):
            client.call("call_write_tool", {})
    assert all(r.headers["Authorization"] == "Bearer test-secret" for r, _ in requests)


def test_lidfly_http_error_does_not_expose_key():
    with (httpx.Client(transport=mcp_transport([], fail=True)) as http,
          pytest.raises(LidFlyError) as error, LidFlyClient("private-test-token", client=http)):
        pass
    assert "401" in str(error.value) and "private-test-token" not in str(error.value)


def test_lidfly_discovery_is_always_read_only():
    requests = []
    with (httpx.Client(transport=mcp_transport(requests)) as http,
          LidFlyClient("test", client=http) as client):
        client.call("search_tools", {"query": "сообщества", "mode": "write"})
        with pytest.raises(LidFlyError, match="только инструменты"):
            client.call("call_tool", {"tool_name": "delete_campaign"})
    assert requests[-1][1]["params"]["arguments"]["mode"] == "read"


def test_lidfly_stdio_bridge_rejects_write_requests(monkeypatch):
    import importlib.util
    import io
    import sys

    spec = importlib.util.spec_from_file_location("bridge", Path("scripts/lidfly_mcp.py"))
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, name, arguments):
            raise LidFlyError("Публикации отключены")

    messages = ["invalid json", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "call_write_tool"}})]
    stdout = io.StringIO()
    monkeypatch.setattr(bridge, "LidFlyClient", FakeClient)
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(messages)))
    monkeypatch.setattr(sys, "stdout", stdout)
    bridge.serve()
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert replies[0]["id"] is None and "error" in replies[0]
    assert replies[1]["result"]["capabilities"] == {"tools": {}}
    assert replies[2]["id"] == 2 and "отключены" in replies[2]["error"]["message"]


def test_lidfly_cannot_route_write_through_read_meta_tool():
    calls = []

    def handle(request):
        data = json.loads(request.content)
        calls.append(data)
        if data["method"] == "notifications/initialized":
            return httpx.Response(202)
        if data["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        else:
            assert data["params"]["name"] == "get_tool_schema"
            result = {"structuredContent": {"mode": "write", "name": "vk_social_create_post"}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})

    with (httpx.Client(transport=httpx.MockTransport(handle)) as http,
          LidFlyClient("test", client=http) as client,
          pytest.raises(LidFlyError, match="отключены")):
        client.call("call_tool", {"tool_name": "vk_social_create_post"})
    assert all(c.get("params", {}).get("name") != "call_tool" for c in calls)
