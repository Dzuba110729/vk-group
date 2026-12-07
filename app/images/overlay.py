"""Pillow: надписи на кириллице, водяной знак группы, итоговый размер под ВК."""

import re
import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = [
    Path(__file__).resolve().parents[2] / "assets" / "fonts" / "caption.ttf",
    Path("/System/Library/Fonts/Supplemental/Impact.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/Library/Fonts/Arial Unicode.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
WATERMARK_FONTS = [
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/Library/Fonts/Arial Unicode.ttf"),
]


def _has_cyrillic(font: ImageFont.FreeTypeFont) -> bool:
    # у шрифта без глифа вернётся «tofu» одинаковой формы для разных букв
    return font.getmask("Я").getbbox() != font.getmask("￿").getbbox() or \
        font.getmask("ж").getbbox() != font.getmask("Я").getbbox()


def clean_caption(text: str) -> str:
    """Убрать эмодзи и прочие символы без глифов в шрифте (иначе рисуются «квадратики»)."""
    text = unicodedata.normalize("NFC", text)
    text = "".join(c for c in text if unicodedata.category(c) not in ("So", "Sk", "Cf", "Cn", "Cs", "Mn"))
    return re.sub(r"[ \t]+", " ", text).strip()


def find_font(size: int, candidates: list[Path] | None = None) -> ImageFont.FreeTypeFont:
    for path in candidates or FONT_CANDIDATES:
        if not path.exists():
            continue
        try:
            font = ImageFont.truetype(str(path), size)
        except OSError:
            continue
        if _has_cyrillic(font):
            return font
    raise RuntimeError("не найден шрифт с кириллицей (положите TTF в assets/fonts/caption.ttf)")


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont,
              max_width: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        line = ""
        for word in para.split():
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not line:
                line = trial
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return lines


def fit_text(draw: ImageDraw.ImageDraw, text: str, max_width: int, max_height: int,
             max_size: int = 96, min_size: int = 22, line_gap: float = 0.15,
             ) -> tuple[ImageFont.FreeTypeFont, list[str], int]:
    """Крупнейший размер шрифта, при котором текст с переносами влезает в рамку."""
    size = max_size
    while True:
        font = find_font(size)
        lines = wrap_text(draw, text, font, max_width)
        step = int(size * (1 + line_gap))
        widest = max((draw.textlength(ln, font=font) for ln in lines), default=0)
        if (len(lines) * step <= max_height and widest <= max_width) or size <= min_size:
            return font, lines, step
        size -= 2


def add_caption(img: Image.Image, text: str, position: str = "bottom", style: str = "outline",
                color: str = "white", margin_ratio: float = 0.06, box_ratio: float = 0.32,
                ) -> Image.Image:
    """Надпись в нижней/верхней/центральной части. style: outline | plate."""
    img = img.convert("RGB")
    text = clean_caption(text)
    if not text:
        return img
    w, h = img.size
    margin = int(w * margin_ratio)
    max_w, max_h = w - 2 * margin, int(h * box_ratio)
    probe = ImageDraw.Draw(img)
    font, lines, step = fit_text(probe, text, max_w, max_h, max_size=int(w * 0.09))
    block_h = len(lines) * step
    y0 = {"top": margin, "center": (h - block_h) // 2}.get(position, h - margin - block_h)
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    if style == "plate":
        pad = int(step * 0.4)
        d.rounded_rectangle((margin // 2, y0 - pad, w - margin // 2, y0 + block_h + pad // 2),
                            radius=pad, fill=(0, 0, 0, 150))
    stroke = max(2, font.size // 18)
    for i, line in enumerate(lines):
        x = (w - d.textlength(line, font=font)) / 2
        d.text((x, y0 + i * step), line, font=font, fill=color,
               stroke_width=stroke if style == "outline" else 0, stroke_fill="black")
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


def add_watermark(img: Image.Image, text: str, opacity: int = 150) -> Image.Image:
    if not text.strip():
        return img
    img = img.convert("RGBA")
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    font = find_font(max(14, img.width // 40), WATERMARK_FONTS)
    pad = img.width // 50
    tw = d.textlength(text, font=font)
    d.text((img.width - tw - pad, img.height - pad - font.size), text, font=font,
           fill=(255, 255, 255, opacity), stroke_width=1, stroke_fill=(0, 0, 0, opacity))
    return Image.alpha_composite(img, layer).convert("RGB")


def fit_to_size(img: Image.Image, size: int = 1080) -> Image.Image:
    """Квадрат size×size (центральная обрезка + ресайз) — ВК нормально показывает 1:1."""
    img = img.convert("RGB")
    side = min(img.size)
    left, top = (img.width - side) // 2, (img.height - side) // 2
    return img.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)


def fit_inside(img: Image.Image, max_side: int = 1280) -> Image.Image:
    """Без обрезки: уменьшить так, чтобы большая сторона была не больше max_side (для фото источника)."""
    img = img.convert("RGB")
    scale = max_side / max(img.size)
    if scale < 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    return img


def fit_photo(img: Image.Image, max_side: int = 1280, min_ratio: float = 0.8,
              max_ratio: float = 1.91) -> Image.Image:
    """Фото источника под ленту ВК: слишком вытянутое режем по центру до 4:5…1.91:1, затем ресайз."""
    img = img.convert("RGB")
    ratio = img.width / img.height
    if ratio > max_ratio:
        w = round(img.height * max_ratio)
        left = (img.width - w) // 2
        img = img.crop((left, 0, left + w, img.height))
    elif ratio < min_ratio:
        h = round(img.width / min_ratio)
        top = (img.height - h) // 2
        img = img.crop((0, top, img.width, top + h))
    return fit_inside(img, max_side)


def compose(src: Path, dst: Path, caption: str = "", watermark: str = "", size: int = 1080,
            position: str = "bottom", style: str = "outline", crop: bool = True) -> Path:
    opened = Image.open(src)
    img = fit_to_size(opened, size) if crop else fit_photo(opened, size + 200)
    if caption:
        img = add_caption(img, caption, position=position, style=style)
    if watermark:
        img = add_watermark(img, watermark)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst, "PNG")
    return dst
