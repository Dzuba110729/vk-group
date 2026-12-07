"""Оформление групп: тексты (LLM) + аватарка и обложка (FLUX + Pillow) + применение через API ВК."""

import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from PIL import Image, ImageDraw

from app.config import CONFIG_DIR, ROOT, GroupConfig
from app.images.base import ImageProvider
from app.images.overlay import clean_caption, find_font, wrap_text
from app.llm.base import LLMProvider
from app.pipeline.brands import sanitize_prompt
from app.pipeline.guard import banned_topic

log = logging.getLogger(__name__)

SETUP_DIR = ROOT / "out" / "setup"
OVERRIDES_PATH = CONFIG_DIR / "branding_overrides.yaml"

MAX_TITLE = 48
MAX_STATUS = 140  # лимит статуса группы в ВК
MAX_DESCRIPTION = 500
MAX_PINNED = 1500
AVATAR_GEN = (1024, 1024)
AVATAR_SIZE = (1000, 1000)
COVER_GEN = (1344, 448)  # 3:1, кратно 16 — ровно пропорция обложки
COVER_SIZE = (1590, 530)

BRANDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "names": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3,
                  "description": f"3 разных варианта названия, до {MAX_TITLE} символов"},
        "status": {"type": "string", "description": f"короткий статус, до {MAX_STATUS} символов"},
        "description": {"type": "string", "description": f"полное описание, до {MAX_DESCRIPTION} символов"},
        "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 5, "maxItems": 8},
        "pinned_post": {"type": "string", "description": "текст закреплённого приветственного поста"},
        "hashtag_rubrics": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3},
        "cover_title": {"type": "string", "description": "надпись на обложке, до 28 символов"},
        "cover_subtitle": {"type": "string", "description": "подпись под ней, до 50 символов, можно ''"},
        "avatar_prompt": {"type": "string", "description": "промпт аватарки, английский, 1–2 предложения"},
        "cover_prompt": {"type": "string", "description": "промпт обложки, английский, 1–2 предложения"},
    },
    "required": ["names", "status", "description", "keywords", "pinned_post", "hashtag_rubrics",
                 "cover_title", "cover_subtitle", "avatar_prompt", "cover_prompt"],
    "additionalProperties": False,
}

# Поля, которые можно переопределить в config/branding_overrides.yaml
OVERRIDABLE = ("title", "status", "description", "pinned_post", "cover_title", "cover_subtitle",
               "screen_name")


class BrandingError(Exception):
    pass


# ---------- тексты ----------
def build_prompt(group: GroupConfig, problems: list[str] | None = None) -> str:
    kind_hint = {
        "news": "Группа публикует новости по теме.",
        "humor": "Группа публикует добрые шутки с картинками.",
        "cards": "Группа публикует открытки-поздравления, «доброе утро/вечер» и праздники.",
    }[group.kind]
    posts = f"{len(group.slots)} раз(а) в день"
    prompt = (
        "Подготовь оформление сообщества ВКонтакте.\n"
        f"Тема: {group.topic}. Рабочее название: {group.title}. {kind_hint} "
        f"Постов {posts}, каждый день.\n"
        f"Стиль картинок группы: {group.image_style or 'не задан'}.\n\n"
        f"- names: 3 РАЗНЫХ варианта названия, каждый до {MAX_TITLE} символов, без эмодзи и КАПСА.\n"
        f"- status: до {MAX_STATUS} символов, одной фразой.\n"
        f"- description: до {MAX_DESCRIPTION} символов: о чём группа, чего ждать, расписание «посты каждый "
        "день». Без выдуманных цифр, обещаний заработка и рекламы.\n"
        "- keywords: 5–8 ключевых слов/категорий (слова, не хэштеги).\n"
        "- pinned_post: приветственный пост до 800 символов, 1–3 эмодзи, в конце 2–5 хэштегов; "
        "приглашает подписаться и рассказывает, что здесь будет.\n"
        "- hashtag_rubrics: 3 хэштега-рубрики группы (с #, одним словом).\n"
        "- cover_title: короткая надпись на обложке (до 28 символов); cover_subtitle: до 50 символов.\n"
        "- avatar_prompt и cover_prompt: по-английски, 1–2 предложения: сюжет, стиль, освещение. "
        "Одна простая символичная сцена или предмет в центре кадра (для круглой аватарки — крупно, "
        "с запасом по краям). БЕЗ текста, букв, цифр, маркировок на предметах, рук, логотипов, названий брендов и марок, БЕЗ людей и лиц.\n"
        "Без политики, религии, войны, медицинских/финансовых советов, мата. Пиши по-русски, живо и честно."
    )
    if problems:
        prompt += "\n\nИСПРАВЬ замечания к прошлой версии:\n" + "\n".join(f"- {p}" for p in problems)
    return prompt


def _norm_tag(t: str) -> str:
    t = "".join(t.split())
    return t if t.startswith("#") else f"#{t.lstrip('#')}"


def validate(data: dict[str, Any]) -> list[str]:
    """Список нарушений лимитов и правил; пустой — всё хорошо."""
    problems: list[str] = []
    names = data.get("names") or []
    if len(names) != 3 or len({n.strip().lower() for n in names}) != 3:
        problems.append("нужно ровно 3 разных названия")
    problems += [f"название длиннее {MAX_TITLE}: {n!r} ({len(n)})" for n in names if not 0 < len(n) <= MAX_TITLE]
    for key, limit in (("status", MAX_STATUS), ("description", MAX_DESCRIPTION), ("pinned_post", MAX_PINNED),
                       ("cover_title", 28), ("cover_subtitle", 50)):
        v = data.get(key, "")
        if len(v) > limit:
            problems.append(f"{key}: {len(v)} символов, максимум {limit}")
        if key in ("status", "description", "pinned_post", "cover_title") and not v.strip():
            problems.append(f"{key}: пусто")
    if not 5 <= len(data.get("keywords") or []) <= 8:
        problems.append("keywords: нужно 5–8")
    if len(data.get("hashtag_rubrics") or []) != 3:
        problems.append("hashtag_rubrics: нужно ровно 3")
    bad = banned_topic(*names, data.get("status", ""), data.get("description", ""),
                       data.get("pinned_post", ""), data.get("cover_title", ""))
    if bad:
        problems.append(f"запрещённая тема в тексте: {bad!r}")
    return problems


def generate_texts(group: GroupConfig, llm: LLMProvider, attempts: int = 3) -> dict[str, Any]:
    problems: list[str] | None = None
    for _ in range(attempts):
        data = llm.generate_json(build_prompt(group, problems), BRANDING_SCHEMA)
        data["names"] = [clean_caption(n) for n in data.get("names", [])]
        data["hashtag_rubrics"] = [_norm_tag(t) for t in data.get("hashtag_rubrics", [])]
        data["keywords"] = [k.strip().lstrip("#") for k in data.get("keywords", [])]
        problems = validate(data)
        if not problems:
            return data
        log.warning("%s: оформление не прошло проверку: %s", group.key, problems)
    raise BrandingError(f"{group.key}: LLM не уложился в лимиты: {problems}")


# ---------- переопределения ----------
def load_overrides(path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = path or OVERRIDES_PATH
    if not path.is_file():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {k: {f: v for f, v in (d or {}).items() if f in OVERRIDABLE and v}
            for k, d in raw.items() if isinstance(d, dict)}


def resolve(data: dict[str, Any], override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Итоговые значения: переопределение > первый вариант названия > ответ LLM."""
    override = override or {}
    final = {
        "title": data["names"][0],
        "status": data["status"],
        "description": data["description"],
        "pinned_post": data["pinned_post"],
        "cover_title": data["cover_title"],
        "cover_subtitle": data["cover_subtitle"],
        "screen_name": "",
    }
    final.update(override)
    if len(final["title"]) > MAX_TITLE:
        raise BrandingError(f"название длиннее {MAX_TITLE} символов: {final['title']!r}")
    return final


# ---------- картинки ----------
def _brand_prompt(group: GroupConfig, text: str) -> str:
    if group.strip_brands:
        text, _ = sanitize_prompt(text)
    # в стиле humor есть «пустое место снизу» — для аватарки/обложки оно мешает
    style = group.brand_style or group.image_style
    return ", ".join(p.rstrip(". ") for p in (style, text, "centered composition, no text, no letters, no numbers, no markings, no people, no hands")
                     if p)


def compose_avatar(raw: Path, out: Path) -> Path:
    img = Image.open(raw).convert("RGB").resize(AVATAR_SIZE, Image.LANCZOS)
    img.save(out)
    return out


def compose_cover(raw: Path, out: Path, title: str, subtitle: str = "") -> Path:
    """1344×448 → апскейл ×1.18 до 1590×530 (пропорция та же, обрезки нет), затем надпись по центру.

    Надпись в центральных ~1100 px: мобильное приложение ВК обрезает обложку по бокам (видно ~1196 px)."""
    img = Image.open(raw).convert("RGB").resize(COVER_SIZE, Image.LANCZOS).convert("RGBA")
    w, h = img.size
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    title, subtitle = clean_caption(title), clean_caption(subtitle)
    max_w = 1060
    size = 120
    while True:
        tfont = find_font(size)
        lines = wrap_text(d, title, tfont, max_w)
        if (len(lines) <= 2 and max(d.textlength(ln, font=tfont) for ln in lines) <= max_w) or size <= 40:
            break
        size -= 4
    step = int(size * 1.1)
    sfont = find_font(34) if subtitle else None
    block_h = len(lines) * step + (50 if subtitle else 0)
    y0 = (h - block_h) // 2
    pad = 36
    widest = max(d.textlength(ln, font=tfont) for ln in lines)
    if subtitle:
        widest = max(widest, d.textlength(subtitle, font=sfont))
    d.rounded_rectangle(((w - widest) / 2 - pad, y0 - pad // 2, (w + widest) / 2 + pad, y0 + block_h + pad // 2),
                        radius=28, fill=(0, 0, 0, 130))
    for i, line in enumerate(lines):
        x = (w - d.textlength(line, font=tfont)) / 2
        d.text((x, y0 + i * step), line, font=tfont, fill="white", stroke_width=max(2, size // 22),
               stroke_fill="black")
    if subtitle:
        x = (w - d.textlength(subtitle, font=sfont)) / 2
        d.text((x, y0 + len(lines) * step + 6), subtitle, font=sfont, fill=(235, 235, 235),
               stroke_width=1, stroke_fill="black")
    Image.alpha_composite(img, layer).convert("RGB").save(out)
    return out


# ---------- сборка пакета ----------
def build_package(group: GroupConfig, llm: LLMProvider, images: ImageProvider | None,
                  out_root: Path = SETUP_DIR, override: dict[str, Any] | None = None,
                  regen_images: bool = False, regen_texts: bool = False) -> Path:
    out = out_root / group.key
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "branding.json"
    data = None
    if json_path.is_file() and not regen_texts:
        try:
            data = json.loads(json_path.read_text(encoding="utf-8")).get("generated")
        except (OSError, ValueError):
            data = None
    if not data:
        data = generate_texts(group, llm)
    final = resolve(data, override)
    files: dict[str, str] = {}
    if images is not None:
        raw_a, raw_c = out / "avatar_raw.png", out / "cover_raw.png"
        if regen_images or not raw_a.exists():
            images.generate(_brand_prompt(group, data["avatar_prompt"]), raw_a, AVATAR_GEN)
        compose_avatar(raw_a, out / "avatar.png")
        if regen_images or not raw_c.exists():
            images.generate(_brand_prompt(group, data["cover_prompt"]), raw_c, COVER_GEN)
        compose_cover(raw_c, out / "cover.png", final["cover_title"], final["cover_subtitle"])
        files.update(avatar="avatar.png", cover="cover.png")
    (out / "pinned_post.txt").write_text(final["pinned_post"] + "\n", encoding="utf-8")
    files["pinned_post"] = "pinned_post.txt"
    package = {
        "group": group.key,
        "topic": group.topic,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "chosen": final,
        "names": data["names"],
        "generated": data,
        "files": files,
    }
    json_path.write_text(json.dumps(package, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


README_HEAD = """# Оформление групп ВК: что куда вставить

Файлы лежат в `out/setup/<ключ группы>/`. Для каждой группы:

1. Откройте группу → **Управление** → **Настройки**: вставьте **название**, **описание**, при желании
   выберите **адрес страницы** (короткое имя) и тематику.
2. **Управление → Настройки → Обложка** (или кнопка «Загрузить обложку» на странице): `cover.png` (1590×530).
3. **Аватар**: наведите на круг аватара → «Загрузить фотографию» → `avatar.png` (1000×1000), выберите круглую
   миниатюру по центру.
4. **Закреплённый пост**: на стене группы «Написать на стене» → вставьте `pinned_post.txt` → опубликуйте →
   «⋯» → «Закрепить».
5. Статус группы — строка под названием на странице (вставьте поле «Статус»).

Если у вас есть `VK_USER_TOKEN` и id групп, всё это умеет сделать `uv run python -m app.main setup-groups --apply`
(каждый шаг с подтверждением). Другое название можно выбрать в `config/branding_overrides.yaml`.
"""


def write_readme(groups: list[GroupConfig], out_root: Path = SETUP_DIR) -> Path:
    parts = [README_HEAD]
    for g in groups:
        p = out_root / g.key / "branding.json"
        if not p.is_file():
            continue
        pkg = json.loads(p.read_text(encoding="utf-8"))
        c, gen = pkg["chosen"], pkg["generated"]
        names = "\n".join(f"   - {n}" for n in pkg["names"])
        parts.append(
            f"\n---\n\n## {g.key} — {c['title']}\n\n"
            f"Папка: `out/setup/{g.key}/` (avatar.png, cover.png, pinned_post.txt, branding.json)\n\n"
            f"- [ ] **Название** (≤{MAX_TITLE}): `{c['title']}`\n  Другие варианты:\n{names}\n"
            f"- [ ] **Статус**: {c['status']}\n"
            f"- [ ] **Описание**:\n\n  > " + c["description"].replace("\n", "\n  > ") + "\n\n"
            f"- [ ] **Тематика / ключевые слова**: {', '.join(gen['keywords'])}\n"
            f"- [ ] **Рубрики-хэштеги**: {' '.join(gen['hashtag_rubrics'])}\n"
            f"- [ ] **Обложка**: `out/setup/{g.key}/cover.png`\n"
            f"- [ ] **Аватар**: `out/setup/{g.key}/avatar.png`\n"
            f"- [ ] **Закреплённый пост**: текст из `out/setup/{g.key}/pinned_post.txt`\n"
        )
    path = out_root / "README.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(parts), encoding="utf-8")
    return path


# ---------- применение через API ----------
def resolve_group_id(group: GroupConfig, groups: list[GroupConfig]) -> int:
    if group.id:
        return abs(group.id)
    ids = [p.strip() for p in os.environ.get("VK_GROUP_IDS", "").split(",") if p.strip()]
    idx = [g.key for g in groups].index(group.key)
    if idx < len(ids) and ids[idx].lstrip("-").isdigit():
        return abs(int(ids[idx]))
    return 0


def apply_package(vk: Any, group: GroupConfig, group_id: int, pkg_dir: Path,
                  confirm: Callable[[str], bool], print_: Callable[[str], None] = print) -> list[tuple[str, bool]]:
    """Применяет пакет к группе. Каждое действие — через confirm(); сбой одного не останавливает остальные."""
    from app.vk.errors import VKAuthError, VKError

    pkg = json.loads((pkg_dir / "branding.json").read_text(encoding="utf-8"))
    c = pkg["chosen"]
    steps: list[tuple[str, Callable[[], object]]] = [
        (f"название и описание группы {group.key} (groups.edit): «{c['title']}»",
         lambda: vk.edit_group(group_id, title=c["title"], description=c["description"],
                               **({"screen_name": c["screen_name"]} if c.get("screen_name") else {}))),
        ("статус группы (status.set)", lambda: vk.call("status.set", group_id=group_id, text=c["status"])),
    ]
    if (pkg_dir / "avatar.png").is_file():
        steps.append(("аватарка (avatar.png)", lambda: vk.set_group_avatar(group_id, pkg_dir / "avatar.png")))
    if (pkg_dir / "cover.png").is_file():
        steps.append(("обложка (cover.png)", lambda: vk.set_group_cover(group_id, pkg_dir / "cover.png")))
    steps.append(("ОПУБЛИКОВАТЬ на стене и закрепить приветственный пост (wall.post + wall.pin)",
                  lambda: vk.post_and_pin(group_id, c["pinned_post"])))
    results: list[tuple[str, bool]] = []
    for label, action in steps:
        if not confirm(label):
            print_(f"  пропущено: {label}")
            results.append((label, False))
            continue
        try:
            action()
        except VKAuthError as e:
            print_(f"  [FAIL] {label}: {e}")
            results.append((label, False))
            break
        except VKError as e:
            print_(f"  [FAIL] {label}: {e} — сделайте вручную по out/setup/README.md")
            results.append((label, False))
            continue
        print_(f"  [OK  ] {label}")
        results.append((label, True))
    return results
