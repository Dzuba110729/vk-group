"""Поиск инструментов, включая локальную установку и CLI приложения ChatGPT."""

import os
import shutil
from pathlib import Path

from app.config import ROOT


def codex_env() -> dict[str, str]:
    """Контентный ИИ не получает ключи Telegram/ВК/LidFly или API вместо подписки."""
    private = {"VK_USER_TOKEN", "VK_GROUP_IDS", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID",
               "LIDFLY_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"}
    return {key: value for key, value in os.environ.items() if key not in private}


def find_tool(name: str) -> str | None:
    local = ROOT / ".tools" / "bin" / name
    if local.is_file():
        return str(local)
    found = shutil.which(name)
    if found:
        return found
    candidates = [Path.home() / ".local" / "bin" / name]
    if name == "codex":
        candidates.append(Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
                               "CodexCLI.app/Contents/MacOS/codex"))
    return next((str(p) for p in candidates if p.is_file()), None)
