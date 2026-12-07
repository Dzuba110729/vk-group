import random
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.config import GroupConfig
from app.main import main
from app.vk.client import VKClient
from app.vk.errors import VKAuthError, VKCaptchaError, VKError, VKRateLimitError
from app.vk.slots import free_slots

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)


def make_client(handler, **kw):
    sleeps: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return VKClient("tok", client=http, sleep=sleeps.append, **kw), sleeps


def form(req: httpx.Request) -> dict:
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def ok(resp):
    return httpx.Response(200, json={"response": resp})


def err(code, msg="x", **extra):
    return httpx.Response(200, json={"error": {"error_code": code, "error_msg": msg, **extra}})


def test_upload_photo(tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"png")

    def handler(req):
        if req.url.path.endswith("photos.getWallUploadServer"):
            assert form(req)["group_id"] == "7"
            return ok({"upload_url": "https://up.vk.test/u"})
        if req.url.host == "up.vk.test":
            assert b"png" in req.content
            return httpx.Response(200, json={"photo": "[{}]", "server": 1, "hash": "h"})
        if req.url.path.endswith("photos.saveWallPhoto"):
            assert form(req)["hash"] == "h"
            return ok([{"owner_id": -7, "id": 55}])
        raise AssertionError(req.url)

    vk, _ = make_client(handler)
    assert vk.upload_wall_photo(7, img) == "photo-7_55"


def test_schedule_post(tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"png")
    seen = {}

    def handler(req):
        if req.url.path.endswith("getWallUploadServer"):
            return ok({"upload_url": "https://up.vk.test/u"})
        if req.url.host == "up.vk.test":
            return httpx.Response(200, json={"photo": "[{}]", "server": 1, "hash": "h"})
        if req.url.path.endswith("saveWallPhoto"):
            return ok([{"owner_id": 1, "id": 2}])
        if req.url.path.endswith("wall.post"):
            seen.update(form(req))
            assert "access_token" not in str(req.url)
            return ok({"post_id": 99})
        raise AssertionError(req.url)

    vk, _ = make_client(handler)
    when = NOW + timedelta(hours=3)
    assert vk.schedule_post(7, "hi", [img], when, now=NOW) == 99
    assert seen["owner_id"] == "-7"
    assert seen["from_group"] == "1"
    assert seen["attachments"] == "photo1_2"
    assert seen["publish_date"] == str(int(when.timestamp()))


@pytest.mark.parametrize(
    "when,text",
    [
        (NOW + timedelta(minutes=1), "x"),
        (NOW + timedelta(days=400), "x"),
        (NOW + timedelta(hours=1), "x" * 16001),
        (datetime(2026, 11, 4, 12, 0), "x"),  # naive
    ],
)
def test_schedule_validation(when, text):
    vk, _ = make_client(lambda r: ok({"post_id": 1}))
    with pytest.raises(ValueError):
        vk.schedule_post(7, text, [], when, now=NOW)


def test_delete_post():
    seen = {}

    def handler(req):
        seen.update(form(req))
        return ok(1)

    vk, _ = make_client(handler)
    vk.delete_post(7, 12)
    assert seen["owner_id"] == "-7" and seen["post_id"] == "12"


def test_list_scheduled_paginates():
    def handler(req):
        off = int(form(req)["offset"])
        items = [{"id": i, "date": 1000 + i} for i in range(off, min(off + 100, 150))]
        return ok({"count": 150, "items": items})

    vk, _ = make_client(handler)
    assert len(vk.list_scheduled(7)) == 150


def test_auth_error():
    vk, _ = make_client(lambda r: err(5, "User authorization failed"))
    with pytest.raises(VKAuthError):
        vk.get_user()


def test_missing_token():
    with pytest.raises(VKAuthError):
        VKClient("")


def test_captcha_error():
    vk, _ = make_client(lambda r: err(14, "Captcha needed", captcha_sid="123", captcha_img="u"))
    with pytest.raises(VKCaptchaError) as e:
        vk.get_user()
    assert e.value.captcha_sid == "123"


def test_flood_retries_then_succeeds():
    calls = []

    def handler(req):
        calls.append(1)
        return err(9, "Flood control") if len(calls) < 3 else ok([{"id": 1}])

    vk, sleeps = make_client(handler)
    assert vk.get_user() == {"id": 1}
    assert len(sleeps) == 2


def test_flood_gives_up():
    vk, sleeps = make_client(lambda r: err(6, "Too many"), retries=2)
    with pytest.raises(VKRateLimitError):
        vk.get_user()
    assert len(sleeps) == 2


def test_generic_error():
    vk, _ = make_client(lambda r: err(100, "bad param"))
    with pytest.raises(VKError) as e:
        vk.get_user()
    assert e.value.code == 100


def test_group_info_new_and_old_format():
    vk, _ = make_client(lambda r: ok({"groups": [{"id": 7, "name": "G"}]}))
    assert vk.get_group_info(7)["name"] == "G"
    vk, _ = make_client(lambda r: ok([{"id": 7, "name": "G"}]))
    assert vk.get_group_info(7)["name"] == "G"


# ---- слоты ----
def group(slots):
    return GroupConfig(key="g", title="g", topic="t", kind="humor", slots=slots)


def test_slots_basic_and_jitter():
    tz = "Europe/Moscow"
    res = free_slots(group(["09:00", "18:00"]), [], tz, 48, now=NOW, rng=random.Random(1))
    assert len(res) >= 3
    zone = ZoneInfo(tz)
    for s in res:
        assert s.tzinfo is not None
        loc = s.astimezone(zone)
        nominal = min(
            (loc.replace(hour=h, minute=0) for h in (9, 18)), key=lambda n: abs(n - loc)
        )
        assert abs(loc - nominal) <= timedelta(minutes=10)
        assert s >= NOW + timedelta(minutes=5)
    assert res == sorted(res)


def test_slots_skip_busy():
    tz = "Europe/Moscow"
    all_ = free_slots(group(["09:00", "18:00"]), [], tz, 48, now=NOW, rng=random.Random(2))
    busy = [int(all_[0].timestamp()) + 5 * 60]  # unix, рядом с первым слотом
    res = free_slots(group(["09:00", "18:00"]), busy, tz, 48, now=NOW, rng=random.Random(2))
    assert len(res) == len(all_) - 1
    assert all(abs(s - datetime.fromtimestamp(busy[0], tz=UTC)) > timedelta(minutes=10)
               for s in res)


# ---- CLI ----
def test_vk_check_without_token(monkeypatch, capsys):
    monkeypatch.setenv("VK_USER_TOKEN", "")
    assert main(["vk-check"]) == 1
    assert "VK_USER_TOKEN не задан" in capsys.readouterr().out
