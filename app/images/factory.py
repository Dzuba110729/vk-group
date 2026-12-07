"""Выбор генератора по настройкам; FLUX остаётся только явной опцией."""

from app.config import ImageSettings
from app.images.base import ImageProvider


def get_images(settings: ImageSettings) -> ImageProvider:
    if settings.provider == "codex":
        from app.images.codex_images import CodexImages

        return CodexImages(settings)
    from app.images.mflux_local import MfluxLocal

    return MfluxLocal(settings)
