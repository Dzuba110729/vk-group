"""Провайдер через `claude -p --output-format json --json-schema …` (подписка Claude Code)."""

import json
import subprocess
from typing import Any

from app.config import ROOT
from app.llm.base import LLMError, LLMProvider, classify_error


class ClaudeCLI(LLMProvider):
    name = "claude"

    def __init__(self, model: str = "sonnet", timeout: int = 180, cwd=ROOT, binary: str = "claude"):
        self.model, self.timeout, self.cwd, self.binary = model, timeout, cwd, binary

    def _generate_once(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        # cwd=корень проекта → подхватывается CLAUDE.md; tools "" → модель только пишет JSON
        cmd = [
            self.binary, "-p", prompt,
            "--output-format", "json",
            "--json-schema", json.dumps(schema, ensure_ascii=False),
            "--model", self.model,
            "--tools", "",
            "--no-session-persistence",
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=self.cwd, capture_output=True, text=True, timeout=self.timeout,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"claude: таймаут {self.timeout}с") from e
        except FileNotFoundError as e:
            raise LLMError(f"claude: бинарник {self.binary!r} не найден") from e

        out = proc.stdout.strip()
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            # при ошибках CLI может писать текст в stderr/stdout без JSON
            msg = (proc.stderr or out or "пустой ответ").strip()[:500]
            raise classify_error(msg)(f"claude: код {proc.returncode}: {msg}") from None

        if data.get("is_error") or proc.returncode != 0:
            msg = str(data.get("result") or proc.stderr or data)[:500]
            if data.get("api_error_status") == 429:
                msg += " 429"
            elif data.get("api_error_status") == 401:
                msg += " 401"
            raise classify_error(msg)(f"claude: {msg}")

        result = data.get("structured_output")
        if result is None:
            # запасной путь: JSON строкой в result
            try:
                result = json.loads(data.get("result", ""))
            except (TypeError, json.JSONDecodeError) as e:
                raise LLMError("claude: нет structured_output и result не JSON") from e
        if not isinstance(result, dict):
            raise LLMError(f"claude: ожидался объект, получено {type(result).__name__}")
        return result
