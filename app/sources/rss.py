"""RSS/Atom-сбор: feedparser + httpx, устойчивый к битым лентам."""

import html
import logging
import re
from calendar import timegm
from datetime import UTC, datetime
from html.parser import HTMLParser

import feedparser
import httpx

from app.config import GroupConfig
from app.sources.models import SourceItem

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; vk-group-bot/0.1; +news-digest)"
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
MAX_BYTES = 3_000_000
SUMMARY_LIMIT = 600
RAW_LIMIT = 4000
_BLOCK_TAGS = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"}
_SKIP_TAGS = {"script", "style", "figure", "figcaption"}
_IMG_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)
_OG_RE = re.compile(
    r"""<meta[^>]+(?:property|name)=["']og:image["'][^>]*content=["']([^"']+)["']"""
    r"""|<meta[^>]+content=["']([^"']+)["'][^>]*(?:property|name)=["']og:image["']""",
    re.IGNORECASE,
)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def clean_html(text: str, limit: int | None = None) -> str:
    """HTML -> чистый текст с нормализованными пробелами, при необходимости обрезанный."""
    if not text:
        return ""
    parser = _Text()
    try:
        parser.feed(text)
        parser.close()
        out = "".join(parser.parts)
    except Exception:  # noqa: BLE001 — битая разметка
        out = re.sub(r"<[^>]+>", " ", text)
    out = re.sub(r"\s+", " ", html.unescape(out)).strip()
    return truncate(out, limit) if limit else out


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "…"


def _is_image_type(mime: str, href: str) -> bool:
    return mime.startswith("image/") or bool(
        re.search(r"\.(jpe?g|png|webp|gif)(\?|$)", href, re.IGNORECASE)
    )


def _find_image(entry) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        for m in entry.get(key, []) or []:
            url = m.get("url")
            if url and (key == "media_thumbnail" or _is_image_type(
                m.get("type", "") or m.get("medium", "image"), url)):
                return url
    for enc in entry.get("enclosures", []) or []:
        url = enc.get("href") or enc.get("url")
        if url and _is_image_type(enc.get("type", ""), url):
            return url
    for link in entry.get("links", []) or []:
        href = link.get("href") or ""
        if href and link.get("rel") == "enclosure" and _is_image_type(link.get("type", ""), href):
            return href
    blobs = [c.get("value", "") for c in entry.get("content", []) or []]
    blobs.append(entry.get("summary", ""))
    for blob in blobs:
        m = _IMG_RE.search(blob or "")
        if m and m.group(1).startswith("http"):
            return m.group(1)
    return None


def _entry_date(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(timegm(t), tz=UTC)
    return None


def parse_feed(content: bytes | str, group_key: str, feed_url: str = "") -> list[SourceItem]:
    """Разбор готового содержимого ленты. Мусорные записи пропускаются."""
    parsed = feedparser.parse(content)
    if not parsed.entries:
        raise ValueError(f"нет записей, возможно не RSS/Atom ({parsed.get('bozo_exception')})")
    items: list[SourceItem] = []
    for e in parsed.entries:
        try:
            item = _entry_to_item(e, group_key, feed_url)
        except Exception as exc:  # noqa: BLE001 — одна кривая запись не валит ленту
            log.debug("запись пропущена (%s): %s", feed_url, exc)
            continue
        if item:
            items.append(item)
    return items


def _entry_to_item(e, group_key: str, feed_url: str) -> SourceItem | None:
    title = clean_html(e.get("title", ""))
    url = (e.get("link") or "").strip()
    if not title or not url:
        return None
    body = ""
    if e.get("content"):
        body = e["content"][0].get("value", "")
    raw = clean_html(body or e.get("summary", ""))
    summary_src = clean_html(e.get("summary", "")) or raw
    return SourceItem(
        group_key=group_key,
        kind="news",
        title=title,
        summary=truncate(summary_src, SUMMARY_LIMIT),
        url=url,
        published_at=_entry_date(e),
        image_url=_find_image(e),
        raw_text=truncate(raw, RAW_LIMIT),
        feed=feed_url,
    )


def _get_limited(
    client: httpx.Client, url: str, max_bytes: int = MAX_BYTES, strict: bool = True
) -> bytes:
    with client.stream("GET", url) as r:
        r.raise_for_status()
        buf = bytearray()
        for chunk in r.iter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                if strict:
                    raise ValueError(f"ответ больше {max_bytes} байт")
                return bytes(buf[:max_bytes])
        return bytes(buf)


def make_client() -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, */*"},
    )


def fetch_feed(url: str, group_key: str, client: httpx.Client) -> list[SourceItem]:
    return parse_feed(_get_limited(client, url), group_key, url)


def collect_group(
    group: GroupConfig,
    client: httpx.Client | None = None,
    stats: dict[str, int | str] | None = None,
) -> list[SourceItem]:
    """Все ленты группы. Упавшая лента логируется и не мешает остальным.

    `stats` (если передан) заполняется: url -> число элементов или текст ошибки.
    """
    own = client is None
    client = client or make_client()
    out: list[SourceItem] = []
    try:
        for url in group.sources:
            try:
                got = fetch_feed(url, group.key, client)
                out.extend(got)
                if stats is not None:
                    stats[url] = len(got)
            except Exception as e:  # noqa: BLE001
                log.warning("лента %s недоступна: %s", url, e)
                if stats is not None:
                    stats[url] = f"ошибка: {e}"
    finally:
        if own:
            client.close()
    return out


def fetch_og_image(url: str, client: httpx.Client) -> str | None:
    """og:image со страницы статьи (читаем только первые ~300 КБ)."""
    try:
        data = _get_limited(client, url, 300_000, strict=False)
    except Exception as e:  # noqa: BLE001
        log.debug("og:image %s: %s", url, e)
        return None
    m = _OG_RE.search(data.decode("utf-8", errors="ignore"))
    if not m:
        return None
    img = html.unescape(m.group(1) or m.group(2))
    return img if img.startswith("http") else None


def enrich_images(items: list[SourceItem], client: httpx.Client | None = None) -> None:
    """Для элементов без картинки пробует og:image (вызывать только для топ-кандидатов)."""
    own = client is None
    client = client or make_client()
    try:
        for it in items:
            if not it.image_url and it.url:
                it.image_url = fetch_og_image(it.url, client)
    finally:
        if own:
            client.close()
