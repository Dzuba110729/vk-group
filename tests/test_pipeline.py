import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest
from PIL import Image

from app.config import GroupConfig, Settings, load_groups
from app.images.base import ImageProvider
from app.llm.base import LLMProvider
from app.pipeline import run
from app.pipeline.guard import banned_topic
from app.pipeline.models import NothingToPost, PostRejected
from app.sources.models import SourceItem

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)


class FakeLLM(LLMProvider):
    name = "fake"

    def __init__(self, ok_after=0, text="Текст поста про Linux."):
        self.calls, self.ok_after, self.text = [], ok_after, text
        self.checks = 0
        self.jokes = self.judged = 0
        self.judge_pick = 0

    def _generate_once(self, prompt, schema):
        self.calls.append(prompt)
        props = schema["properties"]
        if "candidates" in props:
            self.jokes += 1
            return {"candidates": [
                {"format_id": f, "text": f"Шутка {f}", "hashtags": ["юмор"],
                 "overlay_text": f"Подпись {f}", "image_prompt": "a cute cat"}
                for f in ("dialog", "paradox", "antiadvice")]}
        if "index" in props:
            self.judged += 1
            return {"index": self.judge_pick, "reason": "x"}
        if "ok" in props:
            self.checks += 1
            ok = self.checks > self.ok_after
            return {"ok": ok, "issues": [] if ok else ["выдуманная цифра"]}
        return {"title": "Заголовок", "text": self.text, "hashtags": ["it", "#linux"],
                "image_prompt": "a penguin", "overlay_text": "Привет, мир", "source_url": ""}


class FakeImages(ImageProvider):
    def __init__(self):
        self.prompts = []
        self.last_seed = 5

    def generate(self, prompt, out_path, size=None):
        self.prompts.append(prompt)
        Image.new("RGB", (1024, 1024), "teal").save(out_path)
        return out_path


def grp(kind="news", key="it-news", **kw):
    base = {"key": key, "title": "T", "topic": "t", "kind": kind, "slots": ["09:00", "18:00"],
                "image_style": "flat style", "keywords": ["linux"]}
    if kind == "news":
        base["sources"] = ["http://x"]
    return GroupConfig(**{**base, **kw})


def items(n=3):
    return [SourceItem(group_key="it-news", title=["Ядро Linux получило обновление безопасности", "Samsung показала складной смартфон нового поколения", "Яндекс запустил бесплатную нейросеть для всех"][i], summary="про linux",
                       url=f"http://a/{i}", published_at=NOW - timedelta(hours=i + 1),
                       feed="f", image_url=f"http://img/{i}.jpg") for i in range(n)]


def build(tmp_path, g, llm=None, **kw):
    return run.build_post(g, llm=llm or FakeLLM(), images=kw.pop("images", FakeImages()),
                          settings=Settings(), db=tmp_path / "db.sqlite", out_dir=tmp_path / "o",
                          now=NOW, collector=lambda g: items(), **kw)


def test_news_post(tmp_path):
    llm, img = FakeLLM(), FakeImages()
    post = build(tmp_path, grp(), llm, images=img)
    assert post.source_url == "http://a/0" and "Источник: http://a/0" in post.text
    assert post.text.startswith("Заголовок") and "#it #linux" in post.text
    assert post.status == "draft" and post.image_path.exists()
    assert Image.open(post.image_path).size == (1080, 1080)
    assert img.prompts[0].startswith("flat style, a penguin")
    assert "no letters" not in img.prompts[0]  # подпись для новостей не нужна
    assert any("Выбери ОДНУ" in c for c in llm.calls)  # ИИ выбирал новость


def test_retry_then_ok_and_reject(tmp_path):
    llm = FakeLLM(ok_after=2)
    post = build(tmp_path, grp(), llm)
    assert post.meta["check"]["attempts"] == 3
    assert "ПРОШЛЫЙ ВАРИАНТ ОТКЛОНЁН" in llm.calls[-2] or any("ОТКЛОНЁН" in c for c in llm.calls)
    with pytest.raises(PostRejected):
        build(tmp_path, grp(), FakeLLM(ok_after=99))


def test_cards_reject_morning_for_other_rubrics():
    llm = FakeLLM(text="Доброго утра!")
    with pytest.raises(PostRejected, match="доброго утра"):
        run.write_checked(grp("cards"), {"idea": "Дружба", "avoid_morning": True}, llm)
    assert llm.checks == 0


def test_strict_topics_skip_unrelated_news(tmp_path):
    group = grp(key="healthy-living", keywords=["sleep"], require_keywords=True)
    with pytest.raises(NothingToPost):
        run.collect_ranked(group, tmp_path / "missing.db", FakeLLM(), NOW, lambda g: items())
    selected = SourceItem(group_key=group.key, title="Sleep and rest", summary="Study facts",
                          url="https://example.org/sleep", published_at=NOW)
    got = run.collect_ranked(group, tmp_path / "missing.db", FakeLLM(), NOW,
                             lambda g: items() + [selected])
    assert got == [selected]


def test_fresh_sources_precede_archive_even_if_llm_prefers_last(tmp_path):
    g = grp(key="healthy-living", keywords=["sleep"], require_keywords=True)
    fresh = SourceItem(group_key=g.key, title="Sleep study in adults", url="https://e.org/new",
                       summary="sleep facts", published_at=NOW - timedelta(hours=10))
    old = fresh.model_copy(update={"title": "Sleep and everyday rest", "url": "https://e.org/old",
                                  "published_at": NOW - timedelta(days=100)})
    result = run.collect_ranked(g, tmp_path / "missing.db", FakeLLM(), NOW, lambda g: [old, fresh])
    assert result == [fresh, old]
    assert run.collect_ranked(g, tmp_path / "missing.db", FakeLLM(), NOW, lambda g: [old]) == [old]
    assert run._source_dict(old, NOW)["archival"] is True


def test_rejected_fresh_source_uses_older_material(tmp_path):
    class RejectFresh(FakeLLM):
        def _generate_once(self, prompt, schema):
            if "ok" in schema["properties"] and "https://e.org/new" in prompt:
                return {"ok": False, "issues": ["фактов недостаточно"]}
            return super()._generate_once(prompt, schema)
    sources = [SourceItem(group_key="it-news", title=title, summary="linux facts", url=url,
                          published_at=when) for title, url, when in [
        ("New Linux release", "https://e.org/new", NOW),
        ("History of open source", "https://e.org/old", NOW - timedelta(days=200))]]
    llm = RejectFresh()
    post = run.build_post(grp(), llm=llm, images=FakeImages(), settings=Settings(),
                          db=tmp_path / "db", out_dir=tmp_path / "out", now=NOW,
                          collector=lambda g: sources)
    assert post.source_url == "https://e.org/old" and post.meta["source_archival"] is True
    assert "Материал источника от" in post.text
    assert any("старый источник" in p.lower() and "нынешние факты" in p.lower() for p in llm.calls)


def test_seven_daily_groups_with_old_sources_and_no_duplicates(tmp_path, monkeypatch):
    from app.pipeline import recovery
    from app.vk.lidfly_publisher import LidFlyPublisher
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(LidFlyPublisher, "list_day", lambda *a: [])
    _good_photo(monkeypatch)
    writes = []
    def schedule(self, group_id, text, images, when):
        writes.append(group_id)
        return len(writes)
    monkeypatch.setattr(LidFlyPublisher, "schedule_post", schedule)
    def old_source(g):
        return [SourceItem(group_key=g.key, title=f"Research on {g.topic}",
            summary="sleep exercise nutrition food linux AI everyday facts", url=f"https://e.org/{g.key}",
            image_url=f"https://e.org/{g.key}.jpg", published_at=NOW - timedelta(days=30))]
    groups = [group.model_copy(update={"id": index})
              for index, group in enumerate(load_groups(), start=1)]
    args = {"groups": groups, "settings": Settings(publisher="lidfly"), "now": NOW,
            "collector": old_source, "images": FakeImages(), "llm_factory": lambda g: FakeLLM()}
    first = recovery.plan_scheduled(**args)
    assert len(first) == 7 and all(getattr(p, "status", None) == "scheduled" for _, p in first)
    assert len(writes) == 7
    second = recovery.plan_scheduled(**args)
    assert len(second) == 7 and len(writes) == 7
    for key, post in first:
        if key != "cars":
            assert "image_art_direction" in post.meta
        else:
            assert post.meta["image_source"] and "image_provider" not in post.meta


def test_art_direction_changes_each_day_and_survives_image_retry(tmp_path, monkeypatch):
    from app.images.art_direction import choose_art_direction
    g = grp("cards", "cards", rotate_image_style=True)
    art = [choose_art_direction(g, (NOW + timedelta(days=i)).date()) for i in range(42)]
    assert len({(a["style_id"], a["palette_id"]) for a in art}) == 42
    assert all(a["style_id"] != b["style_id"] and a["palette_id"] != b["palette_id"]
               for a, b in pairwise(art))
    class FailImage(FakeImages):
        def generate(self, *a, **kw):
            raise RuntimeError("image offline")
    args = {"llm": FakeLLM(), "settings": Settings(), "db": tmp_path / "db",
            "out_dir": tmp_path / "post", "now": NOW, "resume": True}
    with pytest.raises(RuntimeError, match="image offline"):
        run.build_post(g, images=FailImage(), **args)
    # Даже новая дата не меняет уже сохранённое оформление незавершённого поста.
    image = FakeImages()
    args["now"] = NOW + timedelta(days=1)
    post = run.build_post(g, images=image, **args)
    assert post.meta["image_art_direction"] == art[0]
    assert image.prompts[0].startswith(art[0]["prompt"].rstrip(". "))


def test_disabled_group_never_reaches_generation(tmp_path):
    group = grp("cards", enabled=False)
    images = FakeImages()
    result = run.plan_day(groups=[group], dry_run=True, settings=Settings(),
                          images=images, out_root=tmp_path)
    assert result == [] and images.prompts == []


def test_banned_text_rejected_without_llm_check(tmp_path):
    llm = FakeLLM(text="Выборы президента прошли")
    with pytest.raises(PostRejected, match="запрещённая"):
        build(tmp_path, grp(), llm)
    assert llm.checks == 0


def test_banned_topic():
    assert banned_topic("Новый фронтенд-фреймворк") is None
    assert banned_topic("Путин подписал закон")
    assert banned_topic("Нейросеть написала молитву")


def test_political_news_filtered(tmp_path):
    bad = [SourceItem(group_key="it-news", title="Госдума приняла закон", summary="linux",
                      url="http://p/1", published_at=NOW, feed="f")]
    with pytest.raises(NothingToPost):
        run.build_post(grp(), llm=FakeLLM(), images=FakeImages(), settings=Settings(),
                       db=tmp_path / "d.sqlite", out_dir=tmp_path / "o", now=NOW,
                       collector=lambda g: bad)


def test_humor_has_caption_and_hint(tmp_path):
    img = FakeImages()
    post = build(tmp_path, grp("humor", "humor"), images=img)
    assert "no letters" in img.prompts[0]
    assert post.text.startswith("Шутка dialog") and post.meta["overlay_text"] == "Подпись dialog"
    assert post.source_url == "" and post.meta["topic_id"]
    assert not post.text.startswith("Заголовок")  # заголовок только у новостей
    assert post.image_path.stat().st_size > 0


def test_cards(tmp_path):
    post = build(tmp_path, grp("cards", "cards", watermark="@cards"))
    assert post.meta["occasion"] and post.image_path.exists()


def test_humor_three_candidates_and_judge_picks(tmp_path):
    llm = FakeLLM()
    llm.judge_pick = 2
    img = FakeImages()
    post = build(tmp_path, grp("humor", "humor"), llm, images=img)
    assert llm.jokes == 1 and llm.judged == 1  # один вызов на 3 шутки + один судья
    assert post.text.startswith("Шутка antiadvice") and post.meta["overlay_text"] == "Подпись antiadvice"
    assert len(post.meta["humor_candidates"]) == 3 and post.meta["humor_judge"]["index"] == 2
    judge_prompt = next(c for c in llm.calls if "строгий редактор" in c)
    assert all(f"Шутка {f}" in judge_prompt for f in ("dialog", "paradox", "antiadvice"))
    assert "1–3 строки" in llm.calls[0] and "dialog" in llm.calls[0] and "ЗАПРЕЩЕНО объяснять" in llm.calls[0]


def test_humor_judge_failure_falls_back_to_first(tmp_path):
    class BadJudge(FakeLLM):
        def _generate_once(self, prompt, schema):
            if "строгий редактор" in prompt:
                raise ValueError("boom")
            return super()._generate_once(prompt, schema)

    post = build(tmp_path, grp("humor", "humor"), BadJudge())
    assert post.text.startswith("Шутка dialog") and post.meta["humor_judge"]["index"] == 0


def test_humor_banned_candidate_skipped_by_judge(tmp_path):
    class Spicy(FakeLLM):
        def _generate_once(self, prompt, schema):
            out = super()._generate_once(prompt, schema)
            if "candidates" in schema["properties"]:
                out["candidates"][0]["text"] = "Выборы президента — вот это шутка"
            return out

    llm = Spicy()
    post = build(tmp_path, grp("humor", "humor"), llm)
    judge_prompt = next(c for c in llm.calls if "строгий редактор" in c)
    assert "Выборы" not in judge_prompt and post.text.startswith("Шутка")


def _good_photo(monkeypatch, size=(1200, 800)):
    def fake_fetch(url, dst, min_side=700, **kw):
        Image.new("RGB", size, "red").save(dst)
        return size
    monkeypatch.setattr(run.photo, "fetch_source_photo", fake_fetch)
    monkeypatch.setattr(run.rss, "fetch_og_image", lambda url, client: None)


def test_source_photo_used_with_credit(tmp_path, monkeypatch):
    _good_photo(monkeypatch)
    img, llm = FakeImages(), FakeLLM()
    post = build(tmp_path, grp(use_source_photo=True), llm, images=img)
    assert img.prompts == [] and post.meta["image_source"] == "http://img/0.jpg"
    assert post.text.rstrip().endswith("Фото: источник") and "Источник: http://a/0" in post.text
    assert not any("УСЛОВНАЯ иллюстрация" in c for c in llm.calls)
    assert Image.open(post.image_path).size == (1200, 800)  # без обрезки в квадрат


def _no_photos(monkeypatch):
    def bad(url, dst, min_side=700, **kw):
        raise run.photo.PhotoRejected("мелкое: 100x100")
    monkeypatch.setattr(run.photo, "fetch_source_photo", bad)
    monkeypatch.setattr(run.rss, "fetch_og_image", lambda url, client: None)


def test_no_photo_skips_post_by_default(tmp_path, monkeypatch):
    _no_photos(monkeypatch)
    img, llm = FakeImages(), FakeLLM()
    with pytest.raises(NothingToPost, match="нет подходящего фото"):
        build(tmp_path, grp(use_source_photo=True, strip_brands=True), llm, images=img)
    assert img.prompts == []  # FLUX не вызывался
    assert not any("ИСТОЧНИК" in c for c in llm.calls)  # и текст не писали зря


def test_no_photo_tries_up_to_photo_tries_items(tmp_path, monkeypatch):
    tried = []

    def bad(url, dst, min_side=700, **kw):
        tried.append(url)
        raise run.photo.PhotoRejected("мелкое")
    monkeypatch.setattr(run.photo, "fetch_source_photo", bad)
    monkeypatch.setattr(run.rss, "fetch_og_image", lambda url, client: None)
    with pytest.raises(NothingToPost):
        build(tmp_path, grp(use_source_photo=True, photo_tries=2), FakeLLM(), images=FakeImages())
    assert len(tried) == 2


def test_allow_generated_image_draws_scene_without_cars(tmp_path, monkeypatch):
    _no_photos(monkeypatch)

    class BrandyLLM(FakeLLM):
        def _generate_once(self, prompt, schema):
            out = super()._generate_once(prompt, schema)
            if "image_prompt" in schema["properties"] and "candidates" not in schema["properties"]:
                out["image_prompt"] = "Photorealistic Toyota Camry sedan on a road"
            return out

    img, llm = FakeImages(), BrandyLLM()
    g = grp(use_source_photo=True, strip_brands=True, allow_generated_image=True)
    post = build(tmp_path, g, llm, images=img)
    p = img.prompts[0].lower()
    assert "toyota" not in p and "camry" not in p and "sedan" not in p
    assert "no cars" in p and "highway" in p and post.meta["image_prompt_replaced"] is True
    assert "Фото: источник" not in post.text and "image_source" not in post.meta
    assert any("БЕЗ автомобилей" in c for c in llm.calls)


def test_photo_search_skips_item_without_good_photo(tmp_path, monkeypatch):
    def fake_fetch(url, dst, min_side=700, **kw):
        if url.endswith("/0.jpg"):
            raise run.photo.PhotoRejected("мелкое")
        Image.new("RGB", (1000, 800), "red").save(dst)
        return (1000, 800)
    monkeypatch.setattr(run.photo, "fetch_source_photo", fake_fetch)
    monkeypatch.setattr(run.rss, "fetch_og_image", lambda url, client: None)
    post = build(tmp_path, grp(use_source_photo=True), FakeLLM())
    assert post.meta["image_source"] == "http://img/1.jpg" and post.source_url == "http://a/1"


def test_plan_day_isolates_failures_and_writes_draft(tmp_path):
    groups = [grp(), grp("humor", "humor"), grp("cards", "cards")]
    calls = {"n": 0}

    class Flaky(FakeImages):
        def generate(self, prompt, out_path, size=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("mflux упал")
            return super().generate(prompt, out_path, size)

    res = run.plan_day(dry_run=True, groups=groups, llm_factory=lambda g: FakeLLM(),
                       images=Flaky(), settings=Settings(), out_root=tmp_path / "out", now=NOW,
                       collector=lambda g: items())
    assert isinstance(res[0][1], RuntimeError) and res[1][1].status == "draft"
    data = json.loads((res[2][1].image_path.parent / "post.json").read_text())
    assert data["group"] == "cards" and data["status"] == "draft" and data["publish_date"]
    assert not (tmp_path / "out" / "2026-11-03" / "it-news" / "post.json").exists()


def test_export_without_group_id(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "ROOT", tmp_path)
    group = grp("cards", "cards").model_copy(update={"id": 0})
    post = run.Post(group=group.key, text="Example", publish_date=NOW)
    run.publish(post, group, Settings(publisher="export"))
    assert post.status == "ready"
    assert post.meta["vk_post_id"] is None


def test_publish_requires_token(monkeypatch):
    monkeypatch.delenv("VK_USER_TOKEN", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    from app.pipeline.models import Post
    with pytest.raises(RuntimeError, match="VK_USER_TOKEN"):
        run.publish(Post(group="x", text="t"), grp(id=-1), Settings(publisher="api"))


@pytest.mark.live
def test_live_text_checker():
    from app.images.textcheck import ClaudeTextChecker
    p = Path(__file__).parents[1] / "out" / "test1.png"
    if not p.exists():
        pytest.skip("нет out/test1.png")
    assert ClaudeTextChecker()(p) in (True, False)
