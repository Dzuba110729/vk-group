"""Чередование визуального языка постов, стабильное для группы и дня."""

import hashlib
from datetime import date

from app.config import GroupConfig

STYLES = {
    "news": (
        "precise editorial vector illustration, crisp geometric shapes",
        "layered paper-cut editorial illustration, tactile paper edges and soft shadows",
        "sculptural matte clay 3D editorial illustration, simple rounded forms",
        "expressive gouache editorial painting, visible brush textures",
        "isometric editorial illustration, clean spatial composition",
        "two-tone linocut editorial illustration, bold carved textures",
    ),
    "humor": (
        "playful flat-vector cartoon, bold outlines, one cute animal or object",
        "paper-cut cartoon, layered cutout shapes, one cute animal or object",
        "matte clay 3D cartoon, soft rounded forms, one cute animal or object",
        "hand-painted gouache cartoon, expressive brush strokes, one cute animal or object",
        "comic-strip illustration, lively ink outlines, one cute animal or object",
        "risograph cartoon illustration, grainy ink texture, one cute animal or object",
    ),
    "cards": (
        "gentle watercolor postcard, delicate washes on textured paper",
        "layered paper-cut postcard, tactile edges and soft depth",
        "cozy matte clay 3D postcard, soft rounded shapes",
        "painterly gouache postcard, rich brush textures",
        "embroidered textile postcard, visible threads and soft fabric",
        "delicate linocut postcard, organic carved textures",
    ),
}
PALETTES = (
    "cobalt blue, coral and ivory",
    "forest green, golden yellow and pale linen",
    "terracotta, turquoise and warm white",
    "plum, peach and soft silver",
    "cherry red, sky blue and cream",
    "teal, copper and pale mint",
    "mustard yellow, charcoal and blush pink",
)


def choose_art_direction(group: GroupConfig, day: date) -> dict:
    offset = int.from_bytes(hashlib.sha256(group.key.encode()).digest()[:4], "big")
    index = day.toordinal() + offset
    style_id, palette_id = index % len(STYLES[group.kind]), index % len(PALETTES)
    constraints = "No people, text, lettering, logos or brands."
    if group.kind != "news":
        constraints += " Simple scene; large quiet area at the bottom for a caption added later."
    return {"day": str(day), "style_id": style_id, "palette_id": palette_id,
            "prompt": f"{STYLES[group.kind][style_id]}. Color palette: {PALETTES[palette_id]}. "
                      f"{constraints} This art direction overrides other style or color suggestions; "
                      "preserve only the subject and factual meaning of the scene."}
