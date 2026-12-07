import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import GroupConfig, Settings
from app.llm import claude_cli, codex_cli, schemas
from app.llm.base import LLMAuthError, LLMError, LLMProvider, LLMRateLimitError
from app.llm.claude_cli import ClaudeCLI
from app.llm.codex_cli import CodexCLI
from app.llm.factory import FallbackLLM, get_llm, write_override
from app.llm.openai_api import OpenAIAPI

SCHEMA = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}


def fake_run(stdout="", stderr="", code=0, capture=None):
    def run(cmd, **kw):
        if capture is not None:
            capture.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)
    return run


def cli(**kw) -> ClaudeCLI:
    p = ClaudeCLI(**kw)
    p.retry_delay = 0
    return p


def test_claude_success(monkeypatch):
    calls = []
    out = json.dumps({"is_error": False, "structured_output": {"a": 1}, "result": "{}"})
    monkeypatch.setattr(subprocess, "run", fake_run(out, capture=calls))
    assert cli(model="haiku").generate_json("hi", SCHEMA) == {"a": 1}
    cmd, kw = calls[0]
    assert cmd[:3] == ["claude", "-p", "hi"] and "--json-schema" in cmd and "haiku" in cmd
    assert kw["cwd"] == claude_cli.ROOT


def test_claude_auth_error(monkeypatch):
    out = json.dumps({"is_error": True, "result": "Not logged in · Please run /login"})
    monkeypatch.setattr(subprocess, "run", fake_run(out, code=1))
    with pytest.raises(LLMAuthError):
        cli().generate_json("x", SCHEMA)


def test_claude_rate_limit_no_retry(monkeypatch):
    n = []
    out = json.dumps({"is_error": True, "result": "Claude usage limit reached"})
    monkeypatch.setattr(subprocess, "run", fake_run(out, code=1, capture=n))
    with pytest.raises(LLMRateLimitError):
        cli().generate_json("x", SCHEMA)
    assert len(n) == 1


def test_claude_bad_json_retries(monkeypatch):
    n = []
    monkeypatch.setattr(subprocess, "run", fake_run("not json", capture=n))
    with pytest.raises(LLMError):
        cli().generate_json("x", SCHEMA)
    assert len(n) == 3  # 1 + 2 ретрая


def test_claude_timeout(monkeypatch):
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(subprocess, "run", boom)
    p = cli(timeout=1)
    p.retries = 0
    with pytest.raises(LLMError, match="таймаут"):
        p.generate_json("x", SCHEMA)


def test_codex(monkeypatch):
    def run(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text('{"a": 2}')
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(codex_cli.subprocess, "run", run)
    assert CodexCLI().generate_json("x", SCHEMA) == {"a": 2}


def test_codex_auth(monkeypatch):
    monkeypatch.setattr(subprocess, "run", fake_run(stderr="401 Unauthorized", code=1))
    with pytest.raises(LLMAuthError):
        CodexCLI().generate_json("x", SCHEMA)


def test_openai():
    msg = SimpleNamespace(content='{"a": 3}')
    resp = SimpleNamespace(choices=[SimpleNamespace(message=msg)])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kw: resp)))
    assert OpenAIAPI(client=client).generate_json("x", SCHEMA) == {"a": 3}


class Stub(LLMProvider):
    def __init__(self, name, result=None, exc=None):
        self.name, self.result, self.exc, self.calls = name, result, exc, 0

    def _generate_once(self, prompt, schema):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.result


def test_fallback():
    bad = Stub("a", exc=LLMRateLimitError("limit"))
    good = Stub("b", result={"a": 1})
    assert FallbackLLM([bad, good]).generate_json("x", SCHEMA) == {"a": 1}
    with pytest.raises(LLMError):
        FallbackLLM([bad, Stub("c", exc=LLMError("e"))]).generate_json("x", SCHEMA)


GROUP = GroupConfig(key="g", title="T", topic="t", kind="humor", slots=["09:00"])


def test_factory_chain_and_override(tmp_path):
    ov = tmp_path / "ov.json"
    s = Settings.model_validate({"llm": {"provider": "claude", "fallback": "codex"}})
    llm = get_llm(GROUP, s, ov)
    assert isinstance(llm, FallbackLLM) and [p.name for p in llm.chain] == ["claude", "codex"]

    g2 = GROUP.model_copy(update={"llm_provider": "openai_api"})
    assert get_llm(g2, s, ov).chain[0].name == "openai_api"

    write_override("codex", ov)  # runtime-override главнее группы
    assert get_llm(g2, s, ov).name == "codex"  # fallback==primary отбрасывается
    ov.write_text("мусор")  # битый файл игнорируется
    assert get_llm(g2, s, ov).chain[0].name == "openai_api"
    write_override(None, ov)
    assert not ov.exists()


def test_write_post_and_check_post():
    post = {"title": "t", "text": "x", "hashtags": [], "image_prompt": "p",
            "overlay_text": "", "source_url": ""}
    llm = Stub("s", result=post)
    cards = GROUP.model_copy(update={"kind": "cards"})
    assert schemas.write_post(cards, llm=llm) == post
    news = GROUP.model_copy(update={"kind": "news", "sources": ["u"]})
    with pytest.raises(ValueError):
        schemas.write_post(news, llm=llm)
    prompt = schemas.build_post_prompt(news, {"title": "H", "summary": "S", "url": "http://u"})
    assert "http://u" in prompt and "Источник" in prompt
    assert schemas.check_post(post, llm=Stub("s", result={"ok": True, "issues": []}))["ok"]


@pytest.mark.live
def test_live_claude():
    out = ClaudeCLI(model="haiku", timeout=120).generate_json(
        "Верни a=7", SCHEMA)
    assert out == {"a": 7}


def test_editorial_rules_reach_writer_and_checker():
    from app.config import load_groups

    group = next(g for g in load_groups(include_disabled=True) if g.key == "nutrition")
    source = {"title": "Food labels", "summary": "Facts from source", "url": "https://example.org"}
    prompt = schemas.build_post_prompt(group, source)
    assert group.editorial_rules in prompt
    seen = []

    class Checker:
        def generate_json(self, prompt, schema):
            seen.append(prompt)
            return {"ok": True, "issues": []}

    schemas.check_post({"text": "x"}, source, llm=Checker(), kind="news",
                       editorial_rules=group.editorial_rules)
    assert group.editorial_rules in seen[0] and "Facts from source" in seen[0]


def test_cards_checker_receives_selected_occasion():
    seen = []

    class Checker:
        def generate_json(self, prompt, schema):
            seen.append(prompt)
            return {"ok": False, "issues": ["не тот повод"]}

    result = schemas.check_post({"text": "Доброе утро"}, {"idea": "Открытка другу"},
                                llm=Checker(), kind="cards")
    assert not result["ok"]
    assert "Открытка другу" in seen[0] and "overlay_text" in seen[0]
