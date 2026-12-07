import io

import httpx
import pytest
from PIL import Image

from app.images import photo
from app.pipeline.brands import find_brands, mentions_brand, sanitize_prompt


def test_find_brands_latin_cyrillic_and_models():
    assert find_brands("A black BMW X5 parked") == ["bmw", "x5"]
    assert "тойота" in find_brands("Тойота на дороге")
    assert find_brands("Haval H7 in snow") == ["haval"]
    assert find_brands("a Tesla Model 3 charging") == ["tesla", "model 3"]


def test_ambiguous_words_only_when_capitalized():
    assert not mentions_brand("a smart city with a mini robot and a golf ball, ram of a ship")
    assert find_brands("A Mini parked next to a Smart") == ["mini", "smart"]
    assert not mentions_brand("modern electric car on a city street at dusk")


def test_sanitize_removes_brand_and_adds_generic_tail():
    clean, removed = sanitize_prompt("Photorealistic Toyota Camry SUV on a road, no logos")
    assert removed == ["toyota", "camry"]
    assert not mentions_brand(clean)
    assert "SUV on a road" in clean and "car car" not in clean
    assert clean.endswith("side profile view, no badges, no logos, no text")


def test_sanitize_keeps_clean_prompt_and_force_generic():
    p = "modern electric car on a city street at dusk"
    assert sanitize_prompt(p) == (p, [])
    forced, removed = sanitize_prompt(p, force_generic=True)
    assert removed == [] and forced.startswith(p) and "no badges" in forced


def test_sanitize_brand_only_prompt():
    clean, _ = sanitize_prompt("BMW X5 in snow")
    assert clean.startswith("car in snow") and "bmw" not in clean.lower()


def _png(size, noise=True):
    img = Image.effect_noise(size, 80).convert("RGB") if noise else Image.new("RGB", size, "white")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _client(body, ctype="image/png", headers=None):
    def handler(request):
        return httpx.Response(200, content=body, headers={"content-type": ctype, **(headers or {})})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_photo_ok(tmp_path):
    dst = tmp_path / "raw.png"
    size = photo.fetch_source_photo("http://x/a.png", dst, 700, client=_client(_png((900, 700))))
    assert size == (900, 700) and dst.exists()


@pytest.mark.parametrize("body,ctype,url,msg", [
    (_png((300, 300)), "image/png", "http://x/a.png", "мелкое"),
    (_png((900, 700)), "image/png", "http://x/logo.png", "логотип"),
    (_png((900, 700)), "text/html", "http://x/a.png", "не изображение"),
    (_png((2400, 700)), "image/png", "http://x/a.png", "пропорции"),
    (_png((900, 700), noise=False), "image/png", "http://x/a.png", "однотонное"),
    (b"not an image", "image/png", "http://x/a.png", "не открывается"),
])
def test_fetch_photo_rejects(tmp_path, body, ctype, url, msg):
    with pytest.raises(photo.PhotoRejected, match=msg):
        photo.fetch_source_photo(url, tmp_path / "r.png", 700, client=_client(body, ctype))
    assert not (tmp_path / "r.png").exists()


def test_fetch_photo_size_limit(tmp_path):
    body = _png((900, 700))
    with pytest.raises(photo.PhotoRejected, match="лимит"):
        photo.fetch_source_photo("http://x/a.png", tmp_path / "r.png", 700, max_bytes=1000,
                                 client=_client(body))
    with pytest.raises(photo.PhotoRejected, match="лимит"):
        photo.fetch_source_photo("http://x/a.png", tmp_path / "r.png", 700, max_bytes=10**6,
                                 client=_client(body, headers={"content-length": "99999999"}))


def test_sanitize_does_not_duplicate_safe_phrases():
    clean, _ = sanitize_prompt("modern pickup truck on a road, no badges, no logos, no text", True)
    assert clean.count("no logos") == 1 and clean.endswith("no badges, no logos, no text")


def test_abstract_scene():
    from app.pipeline.brands import ABSTRACT_DEFAULT, abstract_scene
    assert abstract_scene("black SUV on a road") == (ABSTRACT_DEFAULT, True)
    assert abstract_scene("BMW in snow") == (ABSTRACT_DEFAULT, True)
    clean, replaced = abstract_scene("city skyline at dusk")
    assert not replaced and clean.startswith("city skyline at dusk") and "no cars" in clean
