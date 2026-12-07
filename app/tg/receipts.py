"""Подтверждения доставки Telegram, сохраняемые между повторами launchd."""

import fcntl
import hashlib
import os

from app.config import ROOT

RECEIPTS_DIR = ROOT / "data" / "telegram-receipts"


async def send_once(key: str | None, send) -> None:
    """Отметить только успешную отправку; отдельный flock защищает каждый элемент."""
    if key is None:
        await send()
        return
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(key.encode()).hexdigest()
    receipt = RECEIPTS_DIR / f"{digest}.sent"
    with (RECEIPTS_DIR / f"{digest}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists():
            return
        await send()
        temporary = receipt.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text("sent\n")
        temporary.replace(receipt)
