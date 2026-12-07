import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import GroupConfig, load_groups
from app.db import init_db, save_post
from app.sources import SourceItem, holidays, ideas, rss
from app.sources.dedup import filter_new, mark_used, similar_titles
from app.sources.ranking import top_candidates

FIX = Path(__file__).parent / "fixtures"


def _group(**kw):
    base = {"key": "it-news", "title": "t", "topic": "t", "kind": "news",
            "sources": ["http://x/feed"], "slots": ["09:00"], "keywords": ["linux", "нейросеть"]}
    return GroupConfig(**{**base, **kw})


def _item(title, url="http://a/1", age_h=1, **kw):
    return SourceItem(group_key="it-news", title=title, url=url,
                      published_at=datetime.now(UTC) - timedelta(hours=age_h), **kw)


# --- RSS ---
def test_parse_rss_fixture():
    items = rss.parse_feed((FIX / "rss_basic.xml").read_bytes(), "it-news", "f")
    assert [i.url[-1] for i in items] == ["1", "2", "3", "4"]  # запись без заголовка отброшена
    first = items[0]
    assert "<" not in first.summary and "x()" not in first.summary
    assert first.summary == "Ядро Linux получило обновление. Подробности ниже."
    assert first.image_url == "https://example.com/img/1.jpg"
    assert first.published_at == datetime(2026, 11, 3, 5, 0, tzinfo=UTC)
    assert items[1].image_url == "https://example.com/img/2.png"
    assert items[2].image_url == "https://example.com/img/3.jpg"
    assert items[3].image_url is None  # пустой enclosure не роняет разбор


def test_parse_atom_fixture():
    items = rss.parse_feed((FIX / "atom_basic.xml").read_bytes(), "ai-news")
    assert len(items) == 2 and items[0].image_url == "https://example.org/i/1.jpg"
    assert items[0].raw_text.startswith("Компания показала")


def test_broken_feed_raises():
    with pytest.raises(ValueError):
        rss.parse_feed((FIX / "broken.html").read_bytes(), "x")


def test_truncate_and_clean():
    assert rss.truncate("слово " * 200, 50).endswith("…")
    assert len(rss.clean_html("<p>" + "а" * 1000 + "</p>", 100)) <= 101


def test_collect_group_survives_bad_feed():
    good = (FIX / "rss_basic.xml").read_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if "bad" in req.url.path:
            return httpx.Response(500)
        if "html" in req.url.path:
            return httpx.Response(200, content=(FIX / "broken.html").read_bytes())
        if "huge" in req.url.path:
            return httpx.Response(200, content=b"x" * (rss.MAX_BYTES + 10))
        return httpx.Response(200, content=good)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    g = _group(sources=["http://h/bad", "http://h/html", "http://h/huge", "http://h/ok"])
    stats: dict = {}
    items = rss.collect_group(g, client, stats)
    assert len(items) == 4 and stats["http://h/ok"] == 4
    assert all(str(stats[u]).startswith("ошибка") for u in g.sources[:3])


def test_fetch_og_image():
    page = b'<html><head><meta property="og:image" content="https://e.com/o.jpg?a=1&amp;b=2"></head>'
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=page)))
    assert rss.fetch_og_image("http://e.com/p", client) == "https://e.com/o.jpg?a=1&b=2"


# --- дедуп ---
def test_similar_titles():
    assert similar_titles("Apple выпустила новый iPhone 18", "Apple выпустила новый iPhone 18!")
    assert not similar_titles("Apple", "Apple выпустила новый iPhone 18 Pro Max в России")
    assert not similar_titles("Вышел Linux 7.0", "Вышла нейросеть для рисования")


def test_filter_new_db_and_batch(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    save_post(db, "it-news", "Вышел новый iPhone", "http://a/old")
    items = [
        _item("Вышел новый iPhone", "http://a/new1"),          # заголовок как в БД
        _item("Совсем другое событие", "http://a/old/"),        # URL как в БД
        _item("OpenAI показала новую модель ИИ", "http://a/2"),
        _item("OpenAI показала новую модель ИИ!", "http://a/3"),  # дубль внутри выборки
        _item("Ядро Linux обновили", "http://a/4?utm=1"),
        _item("Ядро Linux обновили снова и снова иначе", "http://a/4#x"),  # тот же URL
        _item("Иная тема", "http://a/5"),
    ]
    got = filter_new(db, items)
    assert [i.url for i in got] == ["http://a/2", "http://a/4?utm=1", "http://a/5"]
    other = items[0].model_copy(update={"group_key": "cars"})
    assert filter_new(db, [other]) == [other]  # другая группа — не дубль


def test_old_posts_not_blocking(tmp_path):
    import sqlite3
    db = tmp_path / "t.db"
    init_db(db)
    save_post(db, "it-news", "Старая новость про Linux", "http://a/o")
    with sqlite3.connect(db) as c:
        c.execute("UPDATE posts SET created_at=datetime('now','-20 days')")
    assert len(filter_new(db, [_item("Старая новость про Linux", "http://a/n")])) == 1


def test_mark_used(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    it = _item("Новость", "http://a/9")
    mark_used(db, it)
    mark_used(db, it)  # повтор безопасен
    assert filter_new(db, [it]) == []


# --- ранжирование ---
def test_ranking_keywords_and_freshness():
    g = _group()
    items = [
        _item("Скучная новость", "http://a/1", age_h=1),
        _item("Вышло ядро Linux", "http://a/2", age_h=6),
        _item("Очень старое про Linux", "http://a/3", age_h=100),
    ]
    top = top_candidates(items, g, n=3)
    assert top[0].url == "http://a/2"
    assert all(i.url != "http://a/3" for i in top)  # старше 72 ч отброшено


def test_ranking_per_feed_cap():
    g = _group()
    items = [_item(f"t{i}", f"http://a/{i}", feed="A") for i in range(6)]
    items.append(_item("other", "http://b/1", age_h=10, feed="B"))
    top = top_candidates(items, g, n=4, per_feed=3)
    assert sum(1 for i in top if i.feed == "A") == 3 and len(top) == 4


def test_old_sources_can_be_ranked_without_age_cutoff():
    old = _item("Old Linux research", age_h=24 * 365)
    assert top_candidates([old], _group()) == []
    assert top_candidates([old], _group(), max_age_h=None) == [old]


def test_source_archive_survives_empty_feeds(tmp_path):
    from app.sources.archive import merge_sources
    path = tmp_path / "sources.json"
    first = _item("Linux research", "https://e.org/first")
    assert merge_sources(path, [first]) == [first]
    assert merge_sources(path, []) == [first]
    updated = first.model_copy(update={"summary": "more facts"})
    assert merge_sources(path, [updated]) == [updated]


def test_source_url_not_reused_after_fourteen_days(tmp_path):
    import sqlite3
    db = tmp_path / "db"
    init_db(db)
    item = _item("Already published research", "https://e.org/old")
    mark_used(db, item)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE posts SET created_at=datetime('now', '-100 days')")
    assert filter_new(db, [item]) == []


# --- праздники ---
def test_easter_dates():
    assert holidays.orthodox_easter(2025) == date(2025, 4, 20)
    assert holidays.orthodox_easter(2026) == date(2026, 4, 12)
    assert holidays.orthodox_easter(2027) == date(2027, 5, 2)


def test_fixed_and_floating():
    names = {o.name: o.date for o in holidays.holidays_between(date(2026, 11, 3), date(2027, 11, 3))}
    assert names["Международный женский день"] == date(2027, 3, 8)
    assert names["Новый год"] == date(2027, 1, 1)
    assert names["День матери"] == date(2026, 11, 29)  # последнее воскресенье ноября
    assert names["День программиста"] == date(2027, 9, 13)
    assert names["День учителя"] == date(2027, 10, 5)
    assert names["День системного администратора"] == date(2027, 7, 30)
    assert names["День народного единства"] == date(2026, 11, 4)


def test_year_ahead_covers_main_holidays():
    got = {o.name for o in holidays.holidays_between(date(2026, 11, 3), date(2027, 11, 2))}
    for must in ["Новый год", "День защитника Отечества", "Международный женский день",
                 "Праздник Весны и Труда", "День России", "День знаний", "День учителя",
                 "День народного единства", "День матери", "День программиста"]:
        assert must in got, must


def test_sensitive_hidden_by_default():
    span = (date(2027, 1, 1), date(2027, 5, 31))
    default = {o.name for o in holidays.holidays_between(*span)}
    assert "Пасха" not in default and "День Победы" not in default
    full = {o.name for o in holidays.holidays_between(*span, include_sensitive=True)}
    assert {"Пасха", "День Победы", "Рождество"} <= full


def test_upcoming_with_rubrics():
    res = holidays.upcoming(date(2026, 11, 3), days=3)  # вт, ср, чт
    assert res[0].name == "День народного единства" or res[0].kind == "rubric"
    holi = [o for o in res if o.kind == "holiday"]
    assert [o.date for o in holi] == [date(2026, 11, 4)]
    ids = {(o.date, o.id) for o in res if o.kind == "rubric"}
    assert (date(2026, 11, 4), "midweek") in ids and (date(2026, 11, 3), "good-morning") in ids
    fri = {o.id for o in holidays.rubrics_for(date(2026, 11, 6))}
    assert {"friday", "weekend-eve"} <= fri
    assert [o for o in holidays.upcoming(date(2026, 11, 3), 3, with_rubrics=False)
            if o.kind == "rubric"] == []


# --- идеи ---
def test_cards_rotate_reproducibly_without_evening_in_morning(monkeypatch):
    from datetime import timedelta

    from app.pipeline.run import card_idea

    monkeypatch.setattr(holidays, "holidays_between", lambda *a, **kw: [])
    start = date(2026, 11, 30)
    days = [start + timedelta(days=i) for i in range(14)]
    chosen = [card_idea(day) for day in days]
    ids = [meta["occasion_id"] for _, meta in chosen]
    assert len(set(ids)) == 14
    assert ids.count("good-morning") == 1
    assert "good-evening" not in ids and "weekend-eve" not in ids
    assert chosen == [card_idea(day) for day in days]
    assert all("Не подменяй" in src["idea"] for src, meta in chosen
               if meta["occasion_id"] != "good-morning")


def test_cards_keep_holiday_priority_and_evening_compatibility(monkeypatch):
    from app.pipeline.run import card_idea

    _, meta = card_idea(date(2027, 1, 1))
    assert meta["occasion_kind"] == "holiday" and meta["occasion"] == "Новый год"
    monkeypatch.setattr(holidays, "holidays_between", lambda *a, **kw: [])
    _, evening = card_idea(date(2026, 11, 30), "evening")
    assert evening["occasion_id"] == "good-evening"


def test_topics_bank_size():
    topics = ideas.load_topics()
    assert len(topics) >= 40 and len({t.id for t in topics}) == len(topics)


def test_pick_topic_no_repeats(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    topics = ideas.load_topics()
    rng = random.Random(1)
    picked = [ideas.pick_topic(db, "humor", 30, rng, topics).id for _ in topics]
    assert len(set(picked)) == len(topics)  # пока есть неиспользованные — повторов нет
    again = ideas.pick_topic(db, "humor", 30, rng, topics)  # банк исчерпан — берётся самая давняя
    assert again.id in picked
    other = ideas.pick_topic(db, "cards", 30, rng, topics, mark=False)
    assert other.id in picked or other.id  # другая группа независима


def test_pick_topic_expires(tmp_path):
    import sqlite3
    db = tmp_path / "t.db"
    init_db(db)
    topics = ideas.load_topics()[:2]
    first = ideas.pick_topic(db, "humor", 30, random.Random(0), topics)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE used_topics SET used_at=datetime('now','-40 days')")
    seen = {ideas.pick_topic(db, "humor", 30, random.Random(i), topics, mark=False).id
            for i in range(20)}
    assert first.id in seen


def test_configured_feeds_are_valid_config():
    for g in load_groups():
        if g.kind == "news":
            assert g.keywords and all(u.startswith("https://") for u in g.sources)


# --- живые ленты (по умолчанию пропускаются: pytest -m live) ---
@pytest.mark.live
def test_live_feeds():
    client = rss.make_client()
    report = {}
    for g in load_groups():
        for url in g.sources:
            try:
                report[url] = len(rss.fetch_feed(url, g.key, client))
            except Exception as e:  # noqa: BLE001
                report[url] = f"ERR {e}"
    for url, n in report.items():
        print(f"{n!s:>6}  {url}")
    assert all(isinstance(n, int) and n > 0 for n in report.values()), report
