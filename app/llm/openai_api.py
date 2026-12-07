"""(Опц.) Провайдер через OpenAI API по ключу (extra: `uv sync --extra openai`)."""

import json
import os
from typing import Any

from app.llm.base import LLMError, LLMProvider, classify_error


class OpenAIAPI(LLMProvider):
    name = "openai_api"

    def __init__(self, model: str = "gpt-4.1-mini", timeout: int = 180, client=None):
        self.model, self.timeout = model, timeout
        self._client = client

    def _get_client(self):
        if self._client is None:
            try:
                from openai import OpenAI
            except ImportError as e:
                raise LLMError("openai не установлен: uv sync --extra openai") from e
            self._client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"), timeout=self.timeout)
        return self._client

    def _generate_once(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        client = self._get_client()
        try:
            resp = client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_schema",
                                 "json_schema": {"name": "result", "schema": schema}},
            )
            result = json.loads(resp.choices[0].message.content)
        except LLMError:
            raise
        except json.JSONDecodeError as e:
            raise LLMError(f"openai: ответ не JSON: {e}") from e
        except Exception as e:  # исключения SDK классифицируем по тексту
            raise classify_error(str(e))(f"openai: {e}") from e
        if not isinstance(result, dict):
            raise LLMError("openai: ожидался JSON-объект")
        return result
