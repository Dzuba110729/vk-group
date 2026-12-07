"""Локальный FLUX.1-schnell через подпроцесс `mflux-generate`."""

import fcntl
import logging
import random
import subprocess
from collections.abc import Callable
from pathlib import Path

from app.config import ROOT, ImageSettings, load_settings
from app.images.base import ImageProvider

log = logging.getLogger(__name__)

LOCK_PATH = ROOT / "data" / "mflux.lock"
CAPTION_HINT = "plain empty background area for caption, no letters"


class ImageError(Exception):
    pass


def _which_mflux() -> str:
    import shutil

    found = shutil.which("mflux-generate")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "mflux-generate"
    return str(local) if local.exists() else "mflux-generate"


class MfluxLocal(ImageProvider):
    """Одна генерация за раз (файловый lock между процессами), всегда с --low-ram."""

    def __init__(self, settings: ImageSettings | None = None, lock_path: Path = LOCK_PATH,
                 binary: str | None = None, rng: random.Random | None = None):
        self.cfg = settings or load_settings().images
        self.lock_path = lock_path
        self.binary = binary or _which_mflux()
        self.rng = rng or random.Random()
        self.last_seed: int | None = None

    def next_seed(self) -> int:
        if self.cfg.seed_policy == "fixed":
            return self.cfg.seed
        return self.rng.randrange(1, 2**31)

    def build_cmd(self, prompt: str, out_path: Path, size: tuple[int, int], seed: int) -> list[str]:
        model = Path(self.cfg.model_path)
        model = model if model.is_absolute() else ROOT / model
        return [
            self.binary, "--model", str(model), "--base-model", self.cfg.model,
            "--steps", str(self.cfg.steps), "--width", str(size[0]), "--height", str(size[1]),
            "--low-ram", "--seed", str(seed), "--prompt", prompt, "--output", str(out_path),
        ]

    def generate(self, prompt: str, out_path: Path, size: tuple[int, int] | None = None,
                 seed: int | None = None) -> Path:
        size = size or (self.cfg.width, self.cfg.height)
        seed = self.next_seed() if seed is None else seed
        self.last_seed = seed
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.unlink(missing_ok=True)  # mflux не перезаписывает, а пишет name_1.png
        cmd = self.build_cmd(prompt, out_path, size, seed)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # ждём, пока закончит другая генерация
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False,
                                      timeout=self.cfg.timeout_sec, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired as e:
                raise ImageError(f"mflux: таймаут {self.cfg.timeout_sec}с") from e
            except FileNotFoundError as e:
                raise ImageError(f"mflux: бинарник {self.binary!r} не найден") from e
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        if proc.returncode != 0 or not out_path.exists():
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise ImageError(f"mflux: код {proc.returncode}: {tail}")
        return out_path


def build_prompt(style: str, image_prompt: str, caption: bool = False) -> str:
    parts = [style.strip(), image_prompt.strip()]
    if caption:
        parts.append(CAPTION_HINT)
    return ", ".join(p.rstrip(". ") for p in parts if p)


TextChecker = Callable[[Path], bool]  # True, если на картинке явно нарисован текст


def generate_with_text_check(provider: ImageProvider, prompt: str, out_path: Path,
                             checker: TextChecker | None, retries: int = 2, *, strict: bool = False) -> Path:
    """Генерирует; если checker видит текст — до `retries` повторов с другим seed.

    Надёжной проверки по пикселям нет, поэтому checker опционален (по умолчанию его нет)."""
    path = provider.generate(prompt, out_path)
    if checker is None:
        return path
    for attempt in range(retries):
        try:
            has_text = checker(path)
        except Exception as e:
            if strict:
                raise ImageError(f"не удалось проверить изображение: {e}") from e
            log.warning("проверка текста на картинке не удалась: %s", e)
            return path
        if not has_text:
            return path
        log.info("на картинке виден текст, повтор %d/%d", attempt + 1, retries)
        path = provider.generate(prompt, out_path)
    if strict and checker(path):
        raise ImageError("на последнем изображении остались нежелательные надписи")
    return path
