"""Необязательная проверка «нарисован ли на картинке текст» через `claude -p` (Read картинки).

Проверено на этой машине: claude с --tools Read видит PNG и отвечает за ~6 с (haiku).
Это эвристика модели, не гарантия: мелкие каракули она может пропустить."""

import json
import subprocess
from pathlib import Path

from app.config import ROOT

SCHEMA = {
    "type": "object",
    "properties": {"has_text": {"type": "boolean"}, "seen": {"type": "string"}},
    "required": ["has_text", "seen"],
    "additionalProperties": False,
}


class ClaudeTextChecker:
    def __init__(self, model: str = "haiku", timeout: int = 90, binary: str = "claude"):
        self.model, self.timeout, self.binary = model, timeout, binary

    def __call__(self, path: Path) -> bool:
        prompt = (
            f"Прочитай изображение {Path(path).resolve()} инструментом Read. Есть ли на нём явно "
            "нарисованные буквы, слова или надписи (любые, даже искажённые)? Логотипов и цифр на "
            "номерах авто не считай. has_text=true только если текст заметен; seen — что видно."
        )
        cmd = [self.binary, "-p", prompt, "--output-format", "json", "--json-schema",
               json.dumps(SCHEMA), "--model", self.model, "--tools", "Read",
               "--allowedTools", "Read", "--no-session-persistence"]
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=self.timeout,
                              check=False, stdin=subprocess.DEVNULL)
        data = json.loads(proc.stdout)
        result = data.get("structured_output")
        if not isinstance(result, dict):
            raise TypeError(f"claude: нет structured_output: {str(data)[:200]}")
        return bool(result["has_text"])


class CodexTextChecker:
    """Проверка картинки через vision Codex; без Claude и отдельного API-ключа."""

    def __init__(self, model: str = "", timeout: int = 120, binary: str | None = None):
        from app.tool_paths import find_tool

        self.model, self.timeout = model, timeout
        self.binary = binary or find_tool("codex") or "codex"

    def __call__(self, path: Path) -> bool:
        import tempfile

        from app.tool_paths import codex_env

        with tempfile.TemporaryDirectory(prefix="vk-vision-") as tmp:
            schema, output = Path(tmp) / "schema.json", Path(tmp) / "out.json"
            schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
            cmd = [self.binary, "exec", "--ephemeral", "--ignore-user-config",
                   "--skip-git-repo-check", "--sandbox", "read-only",
                   "--disable", "shell_tool", "--disable", "image_generation",
                   "-c", 'model_reasoning_effort="low"',
                   "--image", str(path.resolve()), "--output-schema", str(schema), "-o", str(output)]
            if self.model:
                cmd += ["-m", self.model]
            cmd.append("Есть ли на приложенной картинке заметные буквы, слова или надписи, "
                       "включая искажённые? Не считай мелкие цифры на номерах. "
                       "Не используй инструменты. Верни has_text и seen по JSON-схеме.")
            proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True,
                                  timeout=self.timeout, check=False, stdin=subprocess.DEVNULL,
                                  env=codex_env())
            if proc.returncode:
                raise RuntimeError(f"codex vision: код {proc.returncode}")
            data = json.loads(output.read_text(encoding="utf-8"))
            if type(data.get("has_text")) is not bool:
                raise ValueError("codex vision: has_text должен быть boolean")
            return data["has_text"]


def get_text_checker(settings):
    if settings.images.provider == "codex":
        return CodexTextChecker(settings.llm.codex_model)
    return ClaudeTextChecker()
