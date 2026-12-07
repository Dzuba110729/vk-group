"""Интерфейс генератора картинок."""

from abc import ABC, abstractmethod
from pathlib import Path


class ImageProvider(ABC):
    @abstractmethod
    def generate(self, prompt: str, out_path: Path, size: tuple[int, int] | None = None) -> Path:
        """Сгенерировать картинку, сохранить в out_path и вернуть путь.

        Каждый вызов использует новый seed (если политика seed не fixed)."""
