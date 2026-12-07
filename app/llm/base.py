"""Интерфейс провайдера LLM. Весь код ходит в ИИ только через него."""

import logging
import time
from abc import ABC, abstractmethod
from typing import Any

log = logging.getLogger(__name__)


class LLMError(Exception):
    """Общая ошибка слоя ИИ (ретраится)."""


class LLMAuthError(LLMError):
    """Сессия/ключ недействительны — нужен ручной вход (не ретраится)."""


class LLMRateLimitError(LLMError):
    """Исчерпан лимит подписки/API (не ретраится, имеет смысл fallback)."""


class LLMProvider(ABC):
    name = "base"
    retries = 2  # дополнительные попытки после первой
    retry_delay = 5.0  # пауза между попытками, сек (растёт линейно)

    def generate_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Вернуть ответ модели, соответствующий JSON-схеме.

        Повторяет только временные ошибки (LLMError); Auth и RateLimit пробрасываются сразу.
        """
        attempt = 0
        while True:
            try:
                return self._generate_once(prompt, schema)
            except (LLMAuthError, LLMRateLimitError):
                raise
            except LLMError as e:
                if attempt >= self.retries:
                    raise
                attempt += 1
                log.warning("%s: попытка %d не удалась (%s), повтор", self.name, attempt, e)
                time.sleep(self.retry_delay * attempt)

    @abstractmethod
    def _generate_once(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Один вызов модели без ретраев."""


AUTH_MARKERS = ("not logged in", "/login", "invalid api key", "authentication", "unauthorized",
                "401", "incorrect api key")
RATE_MARKERS = ("usage limit", "rate limit", "limit reached", "429", "quota", "too many requests",
                "overloaded")


def classify_error(text: str) -> type[LLMError]:
    """По тексту ошибки определить класс исключения."""
    low = text.lower()
    if any(m in low for m in AUTH_MARKERS):
        return LLMAuthError
    if any(m in low for m in RATE_MARKERS):
        return LLMRateLimitError
    return LLMError
