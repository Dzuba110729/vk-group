import json

import httpx
import pytest
from PIL import Image

from app.config import GroupConfig
from app.images.base import ImageProvider
from app.llm.base import LLMProvider
from app.main import main
from app.pipeline import branding
from app.vk.client import VKClient


def make_group(**kw):
    return GroupConfig(**{"key": "it-news", "title": "IT-новости", "topic": "IT", "kind": "news",
                          "sources": ["http://x"], "image_style": "tech", "slots": ["09:00"], **kw})


def good(**kw):
    d = {
        "names": ["IT без воды", "Технопульс", "Байт и чип"],
        "status": "Свежие новости технологий каждый день",
        "description": "Новости IT простыми словами. Посты каждый день.",
        "keywords": ["IT", "гаджеты", "софт", "железо", "стартапы"],
        "pinned_post": "Привет! Здесь новости IT каждый день. #IT #новости",
        "hashtag_rubrics": ["#железо", "#софт", "#гаджеты"],
        "cover_title": "IT без воды", "cover_subtitle": "Новости каждый день",
        "avatar_prompt": "a glowing microchip", "cover_prompt": "abstract circuit board",
    }
    d.update(kw)
    return d


class FakeLLM(LLMProvider):
    name = "fake"
    retry_delay = 0

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def _generate_once(self, prompt, schema):
        self.calls.append(prompt)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class FakeImages(ImageProvider):
    def __init__(self):
        self.calls = []

    def generate(self, prompt, out_path, size=None):
        self.calls.append((prompt, size))
        Image.new("RGB", size, (30, 90, 160)).save(out_path)
        return out_path


def test_package_structure_and_sizes(tmp_path):
    img = FakeImages()
    out = branding.build_package(make_group(), FakeLLM(good()), img, out_root=tmp_path)
    pkg = json.loads((out / "branding.json").read_text(encoding="utf-8"))
    assert pkg["names"] == good()["names"] and pkg["chosen"]["title"] == "IT без воды"
    assert Image.open(out / "avatar.png").size == (1000, 1000)
    assert Image.open(out / "cover.png").size == (1590, 530)
    assert [c[1] for c in img.calls] == [(1024, 1024), (1344, 448)]
    assert "Привет" in (out / "pinned_post.txt").read_text(encoding="utf-8")
    assert "no text" in img.calls[0][0]
    readme = branding.write_readme([make_group()], tmp_path).read_text(encoding="utf-8")
    assert "IT без воды" in readme and "avatar.png" in readme


def test_reuse_texts_and_images(tmp_path):
    llm, img = FakeLLM(good()), FakeImages()
    branding.build_package(make_group(), llm, img, out_root=tmp_path)
    branding.build_package(make_group(), llm, img, out_root=tmp_path, override={"title": "Свой"})
    assert len(llm.calls) == 1 and len(img.calls) == 2
    pkg = json.loads((tmp_path / "it-news" / "branding.json").read_text(encoding="utf-8"))
    assert pkg["chosen"]["title"] == "Свой" and pkg["names"][0] == "IT без воды"


def test_limits_retry_then_fail():
    long = good(names=["x" * 49, "b", "c"])
    llm = FakeLLM(long, good())
    assert branding.generate_texts(make_group(), llm)["names"][0] == "IT без воды"
    assert "исправь" in llm.calls[1].lower()
    with pytest.raises(branding.BrandingError):
        branding.generate_texts(make_group(), FakeLLM(long), attempts=2)


def test_validate_limits():
    assert branding.validate(good()) == []
    assert branding.validate(good(description="я" * 501))
    assert branding.validate(good(keywords=["a"]))
    assert branding.validate(good(status="Выборы и партии"))


def test_override_title_too_long():
    with pytest.raises(branding.BrandingError):
        branding.resolve(good(), {"title": "x" * 49})


def test_overrides_file(tmp_path):
    p = tmp_path / "o.yaml"
    p.write_text("it-news:\n  title: Мой\n  junk: 1\n", encoding="utf-8")
    assert branding.load_overrides(p) == {"it-news": {"title": "Мой"}}
    assert branding.load_overrides(tmp_path / "none.yaml") == {}


def test_apply_without_token_is_clear(capsys, monkeypatch):
    monkeypatch.delenv("VK_USER_TOKEN", raising=False)
    monkeypatch.setattr("app.main.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(branding, "build_package", lambda *a, **k: branding.SETUP_DIR / "it-news")
    monkeypatch.setattr(branding, "write_readme", lambda *a, **k: None)
    assert main(["setup-groups", "--group", "it-news", "--no-images", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "VK_USER_TOKEN" in out and "README.md" in out


def test_apply_package_on_mock_api(tmp_path):
    branding.build_package(make_group(), FakeLLM(good()), FakeImages(), out_root=tmp_path)
    seen = []

    def handler(req: httpx.Request):
        url = str(req.url)
        if "upload" in url:
            return httpx.Response(200, json={"photo": "P", "server": 1, "hash": "H"})
        m = url.rsplit("/", 1)[1]
        seen.append(m)
        if m.startswith("photos.get"):
            return httpx.Response(200, json={"response": {"upload_url": "https://upload.vk/x"}})
        if m == "wall.post":
            return httpx.Response(200, json={"response": {"post_id": 7}})
        return httpx.Response(200, json={"response": 1})

    vk = VKClient("tok", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    asked = []
    res = branding.apply_package(vk, make_group(), 55, tmp_path / "it-news",
                                 lambda label: asked.append(label) or "ОПУБЛИКОВАТЬ" not in label,
                                 print_=lambda s: None)
    assert len(asked) == 5 and [ok for _, ok in res] == [True, True, True, True, False]
    assert "groups.edit" in seen and "photos.saveOwnerCoverPhoto" in seen and "wall.post" not in seen
    assert "photos.saveOwnerPhoto" in seen
