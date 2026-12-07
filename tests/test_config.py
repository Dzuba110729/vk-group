import pytest
from pydantic import ValidationError

from app.config import GroupConfig, load_groups, load_settings


def test_real_configs_load():
    s = load_settings()
    assert s.llm.provider == "codex"
    assert s.images.provider == "codex" and s.publisher == "export"
    groups = load_groups()
    assert [g.key for g in groups] == [
        "it-news", "ai-news", "humor", "cards", "cars", "healthy-living", "nutrition"]


def test_bad_slot_rejected():
    with pytest.raises(ValidationError):
        GroupConfig(key="x", title="t", topic="t", kind="humor", slots=["25:99"])


def test_news_requires_sources():
    with pytest.raises(ValidationError):
        GroupConfig(key="x", title="t", topic="t", kind="news", slots=["09:00"])


def test_duplicate_keys(tmp_path):
    p = tmp_path / "g.yaml"
    g = "- {key: a, title: t, topic: t, kind: humor, slots: ['09:00']}\n"
    p.write_text("groups:\n" + g + g, encoding="utf-8")
    with pytest.raises(ValidationError):
        load_groups(p)


def test_new_group_templates_have_daily_slots():
    active = {g.key for g in load_groups()}
    all_groups = {g.key: g for g in load_groups(include_disabled=True)}
    assert {"healthy-living", "nutrition"} <= active
    for key, slot in [("healthy-living", "13:00"), ("nutrition", "14:00")]:
        group = all_groups[key]
        assert group.enabled and group.id == 0
        assert group.slots == [slot] and group.sources and group.editorial_rules


def test_disabled_groups_still_validate(tmp_path):
    p = tmp_path / "groups.yaml"
    p.write_text("groups:\n- {key: draft, enabled: false, title: t, topic: t, "
                 "kind: news, slots: ['13:00']}\n")
    with pytest.raises(ValidationError):
        load_groups(p)
