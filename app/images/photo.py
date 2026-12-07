"""Фото из источника новости: скачивание с лимитом и проверка качества.

Берём только крупные настоящие фото; логотипы, иконки, превью и баннеры отбрасываем.
"""

import io
import logging
import re
from pathlib import Path

import httpx
from PIL import Image

log = logging.getLogger(__name__)

MAX_BYTES = 8_000_000
MIN_ASPECT, MAX_ASPECT = 0.5, 2.4  # вытянутые баннеры/колонки — не фото
_JUNK_URL = re.compile(r"(logo|favicon|icon|avatar|sprite|placeholder|default[-_]|no[-_]?image|"
                       r"blank|banner|badge|emblem|/\d{2,3}x\d{2,3}/|\.svg|\.gif|\.ico)",
                       re.IGNORECASE)
UA = "Mozilla/5.0 (compatible; vk-group-bot/0.1)"


class PhotoRejected(Exception):
    """Фото не подходит (причина в тексте)."""


def check_url(url: str) -> None:
    if not url.startswith("http"):
        raise PhotoRejected("не http-ссылка")
    m = _JUNK_URL.search(url)
    if m:
        raise PhotoRejected(f"похоже на логотип/превью по URL ({m.group(0)})")


def check_image(img: Image.Image, min_side: int) -> None:
    w, h = img.size
    if min(w, h) < min_side:
        raise PhotoRejected(f"мелкое: {w}x{h}, нужно от {min_side} по меньшей стороне")
    if not MIN_ASPECT <= w / h <= MAX_ASPECT:
        raise PhotoRejected(f"странные пропорции {w}x{h}")
    # логотип на однотонном фоне: почти все пиксели одного цвета
    small = img.convert("RGB").resize((32, 32))
    colors = small.getcolors(1024) or []
    if colors and max(c for c, _ in colors) > 0.9 * 32 * 32:
        raise PhotoRejected("почти однотонное изображение (логотип/заглушка)")


def fetch_source_photo(url: str, dst: Path, min_side: int = 700, max_bytes: int = MAX_BYTES,
                       client: httpx.Client | None = None) -> tuple[int, int]:
    """Скачать фото в dst (ограничение размера), проверить качество. Возвращает (w, h)."""
    check_url(url)
    own = client is None
    client = client or httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA})
    try:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            ctype = r.headers.get("content-type", "").lower()
            if ctype and not ctype.startswith("image/"):
                raise PhotoRejected(f"не изображение ({ctype})")
            if "svg" in ctype or "gif" in ctype:
                raise PhotoRejected(f"формат {ctype} не подходит")
            declared = int(r.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise PhotoRejected(f"файл {declared} байт больше лимита {max_bytes}")
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise PhotoRejected(f"файл больше лимита {max_bytes} байт")
    finally:
        if own:
            client.close()
    try:
        img = Image.open(io.BytesIO(bytes(buf)))
        img.load()
    except Exception as e:
        raise PhotoRejected(f"не открывается как изображение: {e}") from e
    check_image(img, min_side)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(bytes(buf))
    return img.size
