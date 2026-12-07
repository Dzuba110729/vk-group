from datetime import UTC, datetime

import pytest

from app.config import Settings, load_groups
from app.pipeline.models import Post
from app.vk.lidfly_publisher import LidFlyPublisher
from app.vk.publisher import PublisherError


@pytest.mark.parametrize("available", [True, False])
def test_only_pinned_vk_account_is_read(monkeypatch, available):
    import json
    from types import SimpleNamespace

    from app.integrations.lidfly import LidFlyClient, LidFlyError

    monkeypatch.setattr("app.integrations.lidfly.load_settings", lambda: SimpleNamespace(lidfly_connection_id="ours"))
    monkeypatch.setattr("app.integrations.lidfly.load_groups", lambda: [SimpleNamespace(id=123)])
    calls = []

    def call(name, args):
        calls.append((name, args))
        if name == "get_provider_context":
            accounts = [{"tool_args": {"connection_id": "second", "group_id": 999}}]
            if available:
                accounts.append({"tool_args": {"connection_id": "ours", "group_id": 123}})
            return {"structuredContent": {"accounts": accounts}}
        if name == "call_tool":
            assert json.loads(args["arguments_json"]) == {"connection_id": "ours"}
            return {"structuredContent": {"complete": True, "communities": [{"group_id": 123}, {"group_id": 999}]}}
        return {}

    client = LidFlyClient("test")
    monkeypatch.setattr(client, "call", call)
    try:
        if available:
            assert client.communities() == {"complete": True, "communities": [{"group_id": 123}]}
        else:
            with pytest.raises(LidFlyError, match="другой аккаунт не используется"):
                client.communities()
            assert len(calls) == 1
    finally:
        client.close()


def test_ambiguous_verification_only_reads_operation_status():
    calls = []

    class Client:
        def call(self, name, args):
            calls.append((name, args))
            return {"structuredContent": {"outcome": "confirmed_success", "provider_object_ids": ["-1_5"]}}

    result = LidFlyPublisher._verify(Client(), {"outcome": "ambiguous", "operation_id": "op"})
    assert LidFlyPublisher.confirmed_id(result) == 5
    assert calls == [("get_write_operation_status", {"operation_id": "op"})]


@pytest.mark.parametrize("write,expected", [(False, 3), (True, 1)])
def test_transport_retries_reads_but_never_writes(monkeypatch, write, expected):
    import httpx

    from app.integrations.lidfly import LidFlyClient, LidFlyError

    calls = []

    def fail(request):
        calls.append(request)
        raise httpx.ReadTimeout("response lost")

    monkeypatch.setattr("app.integrations.lidfly.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(fail)) as http:
        client = LidFlyClient("test", client=http, allow_writes=True)
        with pytest.raises(LidFlyError, match="ReadTimeout"):
            client.call("call_write_tool" if write else "get_provider_context",
                        {"tool_name": "vk_social_create_post"} if write else {})
    assert len(calls) == expected


def test_lidfly_confirmed_outcome_uses_verified_object_id():
    assert LidFlyPublisher.confirmed_id({"outcome": "confirmed_success",
                                        "provider_object_ids": ["-123456789_7"]}) == 7
    with pytest.raises(PublisherError):
        LidFlyPublisher.confirmed_id({"outcome": "unknown"})


def test_daily_all_groups_have_one_post_even_with_count_two(monkeypatch, tmp_path):
    from app.pipeline import run

    monkeypatch.setattr(run, "ROOT", tmp_path)

    def build(group, **kw):
        kw["out_dir"].mkdir(parents=True)
        return Post(group=group.key, text="test")

    monkeypatch.setattr(run, "build_post", build)
    groups = load_groups()
    results = run.plan_day(dry_run=True, count=2, groups=groups,
                           settings=Settings(publisher="lidfly"), llm_factory=lambda g: None,
                           images=object(), now=datetime(2026, 11, 12, 2, 30, tzinfo=UTC))
    assert len(results) == 7 and all(isinstance(p, Post) for _, p in results)
    assert {k for k, _ in results} == {g.key for g in groups}
