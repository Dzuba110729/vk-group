"""get_llm(group) — выбор провайдера: override-файл > группа > settings.yaml, плюс fallback."""

import json
import logging
from pathlib import Path
from typing import Any

from app.config import ROOT, GroupConfig, Settings, load_settings
from app.llm.base import LLMError, LLMProvider
from app.llm.claude_cli import ClaudeCLI
from app.llm.codex_cli import CodexCLI
from app.llm.openai_api import OpenAIAPI

log = logging.getLogger(__name__)

OVERRIDE_PATH = ROOT / "data" / "provider_override.json"
PROVIDERS = ("claude", "codex", "openai_api")


def build_provider(name: str, settings: Settings) -> LLMProvider:
    cfg = settings.llm
    if name == "claude":
        p: LLMProvider = ClaudeCLI(cfg.model, cfg.timeout_sec)
    elif name == "codex":
        p = CodexCLI(cfg.codex_model, cfg.timeout_sec)
    elif name == "openai_api":
        p = OpenAIAPI(cfg.openai_model, cfg.timeout_sec)
    else:
        raise ValueError(f"неизвестный провайдер: {name!r}")
    p.retries = cfg.retries
    return p


def read_override(path: Path = OVERRIDE_PATH) -> dict[str, str]:
    """{"provider": "codex", "fallback": "claude"} — оба ключа опциональны."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in data.items() if k in ("provider", "fallback") and v in (*PROVIDERS, "none")}


def write_override(provider: str | None, path: Path = OVERRIDE_PATH) -> None:
    """Для Telegram-команды /provider. None — убрать переопределение."""
    if provider is None:
        path.unlink(missing_ok=True)
        return
    if provider not in PROVIDERS:
        raise ValueError(f"неизвестный провайдер: {provider!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"provider": provider}), encoding="utf-8")


class FallbackLLM(LLMProvider):
    """Пробует провайдеров по очереди; на любой LLMError переходит к следующему."""

    def __init__(self, chain: list[LLMProvider]):
        self.chain = chain
        self.name = "+".join(p.name for p in chain)

    def generate_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        last: LLMError | None = None
        for p in self.chain:
            try:
                return p.generate_json(prompt, schema)
            except LLMError as e:
                log.warning("провайдер %s упал: %s", p.name, e)
                last = e
        assert last is not None
        raise last

    def _generate_once(self, prompt, schema):  # pragma: no cover
        return self.generate_json(prompt, schema)


def get_llm(group: GroupConfig | None = None, settings: Settings | None = None,
            override_path: Path = OVERRIDE_PATH) -> LLMProvider:
    settings = settings or load_settings()
    ov = read_override(override_path)
    primary = ov.get("provider") or (group.llm_provider if group else None) or settings.llm.provider
    fallback = ov.get("fallback") or settings.llm.fallback
    names = [primary]
    if fallback != "none" and fallback != primary:
        names.append(fallback)
    chain = [build_provider(n, settings) for n in names]
    return chain[0] if len(chain) == 1 else FallbackLLM(chain)
