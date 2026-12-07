"""Общий интерфейс публикатора: VK API (токен) или браузер (Claude in Chrome)."""

import os
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from app.config import Settings
from app.vk.client import VKClient
from app.vk.errors import VKAuthError


class PublisherError(Exception):
    """Сбой публикации через браузер."""


class NeedsHuman(PublisherError):
    """ВК показал проверку на робота/вход/неожиданный экран — нужен человек, не обходим."""


class BrowserUnavailable(PublisherError):
    """Chrome не запущен или расширение Claude in Chrome не подключено."""


class RunBudgetExceeded(PublisherError):
    """Исчерпан лимит постов за прогон — остальные подождут в очереди."""


class Publisher(ABC):
    name = "base"

    @abstractmethod
    def schedule_post(self, group_id: int, text: str, image_paths: list[str | Path] | None = None,
                      publish_date: datetime | None = None) -> int:
        """Ставит запись в отложку, возвращает id записи (0, если ВК его не показал)."""

    @abstractmethod
    def list_scheduled(self, group_id: int) -> list[dict]:
        """Отложенные записи группы: [{'id', 'date' (unix), 'text'}]."""

    @abstractmethod
    def delete_post(self, group_id: int, post_id: int) -> None: ...


Publisher.register(VKClient)  # API-реализация — существующий клиент
VKClient.name = "api"  # type: ignore[attr-defined]


def get_publisher(settings: Settings) -> Publisher:
    """browser (по умолчанию) или api. api без VK_USER_TOKEN — VKAuthError."""
    if settings.publisher == "export":
        raise PublisherError("Публикация отключена: материалы готовятся локально для LidFly.")
    if settings.publisher == "lidfly":
        from app.vk.lidfly_publisher import LidFlyPublisher

        return LidFlyPublisher()
    if settings.publisher == "api":
        if not os.environ.get("VK_USER_TOKEN", "").strip():
            raise VKAuthError("publisher: api, но VK_USER_TOKEN не задан", 5)
        return VKClient.from_env()
    from app.vk.browser_publisher import BrowserPublisher

    return BrowserPublisher(settings.browser, settings.schedule.timezone)
