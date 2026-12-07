"""Клиент API ВК на httpx.

Почему не vk_api: нам нужны всего 7 методов; vk_api тянет requests, сам логинится по
логину/паролю и плохо мокается. Новые токены VK ID (vk2.a.*) он не умеет, а прямой вызов
https://api.vk.com/method/... с access_token работает с любым токеном. httpx уже в зависимостях,
легко подменяется MockTransport в тестах.
"""

import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from app.vk.errors import (
    VKAuthError,
    VKCaptchaError,
    VKError,
    VKLimitError,
    VKRateLimitError,
)

log = logging.getLogger(__name__)

API_URL = "https://api.vk.com/method/"
API_VERSION = "5.199"

MAX_TEXT_LEN = 16000
MAX_ATTACHMENTS = 10
MAX_POSTPONED = 150  # лимит ВК на отложенные записи (документация: до 150 на стену)
MIN_LEAD = timedelta(minutes=5)  # ближе — ВК может отклонить / опубликует сразу
MAX_LEAD = timedelta(days=365)

AUTH_CODES = {5, 15, 17, 27, 28, 1051}
RATE_CODES = {6, 9, 29}  # 6 — много запросов/сек, 9 — flood control, 29 — лимит метода
RETRY_PAUSE = {6: 1.0, 9: 20.0, 29: 60.0, 10: 3.0}  # секунды (умножаются на номер попытки)


class VKClient:
    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not token:
            raise VKAuthError("VK_USER_TOKEN не задан", 5)
        self._token = token
        self._http = client or httpx.Client(timeout=60)
        self._retries = retries
        self._sleep = sleep

    @classmethod
    def from_env(cls, **kw) -> "VKClient":
        return cls(os.environ.get("VK_USER_TOKEN", "").strip(), **kw)

    # ---- низкий уровень ----
    def call(self, method: str, **params):
        """Вызов метода API с ретраями на 6/9/29/10. Токен идёт в теле POST, не в URL."""
        data = {k: v for k, v in params.items() if v is not None}
        data.update(access_token=self._token, v=API_VERSION)
        for attempt in range(1, self._retries + 2):
            try:
                resp = self._http.post(API_URL + method, data=data)
                resp.raise_for_status()
                body = resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as e:
                if attempt > self._retries:
                    raise VKError(f"{method}: сетевая ошибка: {e}") from e
                self._sleep(2.0 * attempt)
                continue
            err = body.get("error")
            if not err:
                return body["response"]
            code = int(err.get("error_code", 0))
            msg = err.get("error_msg", "")
            if code == 14:
                raise VKCaptchaError(
                    f"{method}: ВК требует капчу ({msg})",
                    str(err.get("captcha_sid", "")),
                    err.get("captcha_img", ""),
                )
            if code in AUTH_CODES:
                raise VKAuthError(f"{method}: {msg} (код {code}). Проверьте токен и права", code)
            if code == 214:
                raise VKLimitError(f"{method}: {msg} (код 214: лимит записей)", code)
            if code in RATE_CODES or code == 10:
                if attempt > self._retries:
                    cls = VKRateLimitError if code in RATE_CODES else VKError
                    raise cls(f"{method}: {msg} (код {code}), ретраи исчерпаны", code)
                pause = RETRY_PAUSE[code] * attempt
                log.warning("VK %s: код %s, пауза %.0f с", method, code, pause)
                self._sleep(pause)
                continue
            raise VKError(f"{method}: {msg} (код {code})", code)
        raise VKError(f"{method}: не удалось выполнить")  # недостижимо

    # ---- фото ----
    def upload_wall_photo(self, group_id: int, image_path: str | Path) -> str:
        """Загружает картинку на стену группы, возвращает 'photo{owner}_{id}'."""
        path = Path(image_path)
        if not path.is_file():
            raise VKError(f"файл не найден: {path}")
        server = self.call("photos.getWallUploadServer", group_id=group_id)
        with path.open("rb") as f:
            try:
                resp = self._http.post(server["upload_url"], files={"photo": (path.name, f)})
                resp.raise_for_status()
                up = resp.json()
            except (httpx.HTTPError, ValueError) as e:
                raise VKError(f"загрузка фото не удалась: {e}") from e
        if not up.get("photo") or up.get("photo") == "[]":
            raise VKError(f"сервер загрузки вернул пустой ответ: {up}")
        saved = self.call(
            "photos.saveWallPhoto",
            group_id=group_id,
            photo=up["photo"],
            server=up["server"],
            hash=up["hash"],
        )
        p = saved[0]
        return f"photo{p['owner_id']}_{p['id']}"

    # ---- записи ----
    def schedule_post(
        self,
        group_id: int,
        text: str,
        image_paths: list[str | Path] | None = None,
        publish_date: datetime | None = None,
        from_group: bool = True,
        *,
        now: datetime | None = None,
    ) -> int:
        """Ставит запись в отложку ВК, возвращает post_id."""
        if publish_date is None or publish_date.tzinfo is None:
            raise ValueError("publish_date обязателен и должен быть с часовым поясом")
        if len(text) > MAX_TEXT_LEN:
            raise ValueError(f"текст {len(text)} символов, максимум {MAX_TEXT_LEN}")
        paths = list(image_paths or [])
        if len(paths) > MAX_ATTACHMENTS:
            raise ValueError(f"вложений {len(paths)}, максимум {MAX_ATTACHMENTS}")
        now = now or datetime.now(UTC)
        if publish_date < now + MIN_LEAD:
            raise ValueError(f"publish_date должна быть минимум через {MIN_LEAD} от сейчас")
        if publish_date > now + MAX_LEAD:
            raise ValueError("publish_date дальше чем через год — ВК не примет")
        attachments = [self.upload_wall_photo(group_id, p) for p in paths]
        res = self.call(
            "wall.post",
            owner_id=-group_id,
            from_group=1 if from_group else 0,
            message=text,
            attachments=",".join(attachments) or None,
            publish_date=int(publish_date.timestamp()),
        )
        return int(res["post_id"])

    def delete_post(self, group_id: int, post_id: int) -> None:
        self.call("wall.delete", owner_id=-group_id, post_id=post_id)

    def list_scheduled(self, group_id: int) -> list[dict]:
        """Все отложенные записи группы: [{'id', 'date' (unix), 'text', ...}]."""
        items: list[dict] = []
        while True:
            res = self.call(
                "wall.get", owner_id=-group_id, filter="postponed", count=100, offset=len(items)
            )
            chunk = res.get("items", [])
            items.extend(chunk)
            if not chunk or len(items) >= res.get("count", 0):
                return items

    def has_room(self, group_id: int, need: int = 1) -> bool:
        """Влезут ли ещё `need` записей в лимит отложки (150)."""
        return len(self.list_scheduled(group_id)) + need <= MAX_POSTPONED

    # ---- оформление группы ----
    def _upload_file(self, upload_url: str, path: Path) -> dict:
        if not path.is_file():
            raise VKError(f"файл не найден: {path}")
        with path.open("rb") as f:
            try:
                resp = self._http.post(upload_url, files={"photo": (path.name, f)})
                resp.raise_for_status()
                up = resp.json()
            except (httpx.HTTPError, ValueError) as e:
                raise VKError(f"загрузка картинки не удалась: {e}") from e
        if not up.get("photo") or up.get("photo") == "[]":
            raise VKError(f"сервер загрузки вернул пустой ответ: {up}")
        return up

    def edit_group(self, group_id: int, **fields) -> None:
        """groups.edit: title, description, screen_name, website, …"""
        self.call("groups.edit", group_id=group_id, **fields)

    def set_group_avatar(self, group_id: int, image_path: str | Path) -> None:
        server = self.call("photos.getOwnerPhotoUploadServer", owner_id=-group_id)
        up = self._upload_file(server["upload_url"], Path(image_path))
        self.call("photos.saveOwnerPhoto", server=up.get("server"), hash=up.get("hash"),
                  photo=up["photo"])

    def set_group_cover(self, group_id: int, image_path: str | Path, size: tuple[int, int] = (1590, 530)) -> None:
        server = self.call("photos.getOwnerCoverPhotoUploadServer", group_id=group_id,
                           crop_x=0, crop_y=0, crop_x2=size[0], crop_y2=size[1])
        up = self._upload_file(server["upload_url"], Path(image_path))
        self.call("photos.saveOwnerCoverPhoto", hash=up.get("hash"), photo=up["photo"])

    def post_and_pin(self, group_id: int, text: str) -> int:
        """Публикует запись от имени группы СРАЗУ и закрепляет её. Возвращает post_id."""
        res = self.call("wall.post", owner_id=-group_id, from_group=1, message=text)
        post_id = int(res["post_id"])
        self.call("wall.pin", owner_id=-group_id, post_id=post_id)
        return post_id

    # ---- информация ----
    def get_user(self) -> dict:
        return self.call("users.get")[0]

    def get_group_info(self, group_id: int) -> dict:
        res = self.call(
            "groups.getById",
            group_id=group_id,
            fields="can_post,is_admin,admin_level,members_count",
        )
        groups = res.get("groups", []) if isinstance(res, dict) else res
        if not groups:
            raise VKError(f"группа {group_id} не найдена")
        return groups[0]
