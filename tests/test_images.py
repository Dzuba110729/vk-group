import fcntl
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from app.config import ImageSettings
from app.images import overlay
from app.images.base import ImageProvider
from app.images.mflux_local import (
    ImageError,
    MfluxLocal,
    build_prompt,
    generate_with_text_check,
)


def provider(tmp_path, **kw):
    return MfluxLocal(ImageSettings(**kw), lock_path=tmp_path / "l.lock", binary="mflux-generate")


def fake_run(capture, write=True, code=0):
    def run(cmd, **kw):
        capture.append((cmd, kw))
        if write:
            Path(cmd[cmd.index("--output") + 1]).write_bytes(b"png")
        return subprocess.CompletedProcess(cmd, code, "", "boom")
    return run


def test_cmd_flags_and_low_ram(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", fake_run(calls))
    out = provider(tmp_path, seed_policy="fixed", seed=7).generate("a cat", tmp_path / "o" / "x.png")
    cmd, kw = calls[0]
    assert out.exists() and "--low-ram" in cmd
    assert cmd[cmd.index("--seed") + 1] == "7" and cmd[cmd.index("--steps") + 1] == "4"
    assert cmd[cmd.index("--base-model") + 1] == "schnell" and kw["timeout"] == 360


def test_stale_output_removed_before_run(tmp_path, monkeypatch):
    out = tmp_path / "x.png"
    out.write_bytes(b"old")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (seen.append(out.exists()),
                        out.write_bytes(b"new"), subprocess.CompletedProcess(cmd, 0, "", ""))[2])
    provider(tmp_path).generate("x", out)
    assert seen == [False] and out.read_bytes() == b"new"


def test_random_seed_differs(tmp_path):
    p = provider(tmp_path)
    assert len({p.next_seed() for _ in range(5)}) > 1


def test_failure_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", fake_run([], write=False, code=1))
    with pytest.raises(ImageError, match="boom"):
        provider(tmp_path).generate("x", tmp_path / "x.png")

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ImageError, match="таймаут"):
        provider(tmp_path).generate("x", tmp_path / "x.png")


def test_lock_serializes(tmp_path, monkeypatch):
    p = provider(tmp_path)
    order = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (order.append("run"),
                        Path(cmd[cmd.index("--output") + 1]).write_bytes(b"x"),
                        subprocess.CompletedProcess(cmd, 0, "", ""))[2])
    with (tmp_path / "l.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t = threading.Thread(target=p.generate, args=("x", tmp_path / "a.png"))
        t.start()
        time.sleep(0.3)
        assert order == []  # ждёт lock
        fcntl.flock(held, fcntl.LOCK_UN)
    t.join(5)
    assert order == ["run"]


def test_build_prompt():
    assert build_prompt("cartoon.", "a cat") == "cartoon, a cat"
    assert "no letters" in build_prompt("s", "p", caption=True)


class Counting(ImageProvider):
    def __init__(self):
        self.n = 0

    def generate(self, prompt, out_path, size=None):
        self.n += 1
        return out_path


def test_text_retries():
    img = Counting()
    generate_with_text_check(img, "p", Path("x.png"), lambda p: True, retries=2)
    assert img.n == 3
    img = Counting()
    generate_with_text_check(img, "p", Path("x.png"), lambda p: img.n < 2, retries=2)
    assert img.n == 2
    img = Counting()
    generate_with_text_check(img, "p", Path("x.png"), None)
    assert img.n == 1

    def broken(p):
        raise RuntimeError("no claude")
    img = Counting()
    generate_with_text_check(img, "p", Path("x.png"), broken)
    assert img.n == 1


# --- overlay ---
def test_find_font_has_cyrillic():
    assert overlay.find_font(30).getmask("Ж").getbbox() is not None


def test_caption_draws_text_in_bottom():
    base = Image.new("RGB", (1024, 1024), (200, 200, 200))
    out = overlay.add_caption(base, "С добрым утром! Хорошего дня и отличного настроения всем")
    assert out.size == base.size
    top = out.crop((0, 0, 1024, 600))
    assert top.getextrema() == base.crop((0, 0, 1024, 600)).getextrema()  # сверху не тронуто
    bottom = out.crop((0, 650, 1024, 1024))
    assert bottom.getextrema() != base.crop((0, 650, 1024, 1024)).getextrema()


def test_fit_text_wraps_and_shrinks():
    d = Image.new("RGB", (10, 10))
    from PIL import ImageDraw
    draw = ImageDraw.Draw(d)
    font, lines, step = overlay.fit_text(draw, "очень " * 40, 800, 300, max_size=90)
    assert len(lines) > 1 and len(lines) * step <= 300 or font.size == 22
    assert max(draw.textlength(ln, font=font) for ln in lines) <= 800


def test_compose_size_and_watermark(tmp_path):
    src = tmp_path / "s.png"
    Image.new("RGB", (1024, 768), "blue").save(src)
    out = overlay.compose(src, tmp_path / "o" / "d.png", caption="Привет", watermark="@группа",
                          size=1080)
    assert Image.open(out).size == (1080, 1080)


def test_empty_caption_is_noop():
    img = Image.new("RGB", (100, 100), "red")
    assert overlay.add_caption(img, "  ").getpixel((5, 5)) == (255, 0, 0)


def test_clean_caption_strips_emoji():
    assert overlay.clean_caption("Доброе утро! ☀️ Пусть  день 🌞 будет") == "Доброе утро! Пусть день будет"
    assert overlay.clean_caption("Йод и ёж — это да") == "Йод и ёж — это да"


def test_compose_without_crop_keeps_aspect(tmp_path):
    src = tmp_path / "w.png"
    Image.new("RGB", (1600, 1000), "green").save(src)
    out = overlay.compose(src, tmp_path / "d.png", size=1080, crop=False)
    assert Image.open(out).size == (1280, 800)


def test_fit_photo_crops_extreme_aspect():
    assert overlay.fit_photo(Image.new("RGB", (3000, 1000)), 1280).size == (1280, 670)  # 1.91:1
    assert overlay.fit_photo(Image.new("RGB", (800, 2000)), 1280).size == (800, 1000)  # 4:5
