"""Отложенные записи через LidFly с постоянным request_key и журналом намерений."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from app.config import ROOT
from app.integrations.lidfly import LidFlyClient, LidFlyError, result_data
from app.vk.publisher import Publisher, PublisherError


class LidFlyPublisher(Publisher):
    name = "lidfly"

    @staticmethod
    def _store(path, data):
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False))
        temporary.replace(path)

    @staticmethod
    def confirmed_id(result):
        if result.get("outcome", result.get("status")) != "confirmed_success":
            raise PublisherError("LidFly: исход публикации требует проверки: "
                                 + str(result.get("outcome", result.get("status"))))
        ids = result.get("provider_object_ids", [])
        if ids and re.fullmatch(r"-?\d+_\d+", str(ids[0])):
            return int(str(ids[0]).split("_")[-1])
        payload = result.get("result", result.get("data", result))
        post_id = payload.get("post_id", payload.get("id"))
        if not post_id:
            raise PublisherError("LidFly не вернул подтверждённый ID записи")
        return int(post_id)

    def _client(self):
        return LidFlyClient(allow_writes=True)

    @staticmethod
    def _read(c, name, args):
        c.call("get_tool_schema", {"tool_name": name})
        return result_data(c.call("call_tool", {"tool_name": name, "arguments_json": json.dumps(args)}))

    @staticmethod
    def _write(c, name, args):
        c.call("get_tool_schema", {"tool_name": name})
        return result_data(c.call("call_write_tool", {"tool_name": name, "arguments_json": json.dumps(args)}))

    @staticmethod
    def _scope(c, group_id):
        groups = c.communities()["communities"]
        item = next((g for g in groups if g["group_id"] == abs(group_id)), None)
        if not item or item.get("role") not in ("admin", "editor"):
            raise PublisherError("LidFly: нет прав на сообщество")
        return {"connection_id": item["connection_id"], "group_id": abs(group_id)}

    @staticmethod
    def _verify(c, result):
        if result.get("outcome", result.get("status")) != "confirmed_success" and result.get("operation_id"):
            return result_data(c.call("get_write_operation_status", {"operation_id": result["operation_id"]}))
        return result

    def list_scheduled(self, group_id):
        with self._client() as c:
            args = self._scope(c, group_id)
            now = datetime.now(UTC)
            data = self._read(c, "vk_social_get_posts", {**args,
                "start_time": int(now.timestamp()), "end_time": int((now + timedelta(days=3)).timestamp()),
                "timezone": "Europe/Moscow", "filter": "postponed", "limit": 1000})
            if data.get("complete") is False:
                raise PublisherError("LidFly: неполное чтение отложки")
            items = data.get("items", data.get("posts", []))
            return [{"id": p.get("id", p.get("post_id", 0)), "date": p.get("date", p.get("publish_date")),
                     "text": p.get("text", p.get("message", ""))} for p in items]

    def list_day(self, group_id, start, end):
        """Читаем и стену, и отложку: прошедший слот тоже занят."""
        with self._client() as c:
            scope = self._scope(c, group_id)
            posts = []
            for kind in ("published", "postponed"):
                data = self._read(c, "vk_social_get_posts", {**scope, "start_time": int(start.timestamp()),
                    "end_time": int(end.timestamp()), "timezone": "Europe/Moscow", "filter": kind, "limit": 1000})
                if data.get("complete") is not True:
                    raise PublisherError("LidFly: неполное чтение дня; новая запись не отправлена")
                posts.extend(data.get("posts", data.get("items", [])))
            return posts

    def _resolve(self, c, result, args):
        """Неопределённый wall.post подтверждаем чтением, без новой записи."""
        try:
            result = self._verify(c, result)
            if result.get("outcome", result.get("status")) == "confirmed_success":
                return result
        except LidFlyError:
            # Статус мог временно не отвечать; точное чтение стены независимо.
            result = {**result, "status_read_failed": True}
        matches = {}
        for kind in ("postponed", "published"):
            data = self._read(c, "vk_social_get_posts", {
                "connection_id": args["connection_id"], "group_id": args["group_id"],
                "start_time": args["publish_date"] - 60, "end_time": args["publish_date"] + 60,
                "timezone": "Europe/Moscow", "filter": kind, "limit": 1000})
            for p in data.get("posts", data.get("items", [])):
                if (p.get("text", p.get("message")) == args["message"]
                        and p.get("date", p.get("publish_date")) == args["publish_date"]
                        and p.get("owner_id", -args["group_id"]) == -args["group_id"]
                        and sum(a.get("type") == "photo" for a in p.get("attachments", []))
                        >= len(args.get("images", []))):
                    post_id = p.get("post_id", p.get("id"))
                    if post_id:
                        matches[post_id] = p
        if len(matches) == 1:
            return {"outcome": "confirmed_success", "provider_object_ids": [
                f'-{args["group_id"]}_{next(iter(matches))}'], "reconciled_by": "exact_readback"}
        raise PublisherError("LidFly: исход записи пока не подтверждён; сохранена для проверки без повторной публикации")

    def schedule_post(self, group_id, text, image_paths=None, publish_date=None):
        if publish_date is None:
            raise PublisherError("LidFly: требуется будущий слот минимум через 5 минут")
        images = [Path(p) for p in image_paths or []]
        fingerprint = hashlib.sha256((str(group_id)+str(int(publish_date.timestamp()))+text+
            "".join(hashlib.sha256(p.read_bytes()).hexdigest() for p in images)).encode()).hexdigest()
        directory = ROOT / "data" / "lidfly-operations"
        directory.mkdir(parents=True, exist_ok=True)
        journal = directory / (fingerprint + ".json")
        result_path = directory / (fingerprint+"-result.json")
        if result_path.exists():
            cached = json.loads(result_path.read_text())
            if cached.get("outcome", cached.get("status")) == "confirmed_success":
                return self.confirmed_id(cached)
        with self._client() as c:
            if result_path.exists():
                # Не отправляем повторную запись, даже с прежним ключом: сначала чтение статуса.
                args = json.loads(journal.read_text())
                result = self._resolve(c, json.loads(result_path.read_text()), args)
                self._store(result_path, result)
                return self.confirmed_id(result)
            if journal.exists():
                args = json.loads(journal.read_text())
                # Ответ мог потеряться. Сначала чтение; затем только прежний
                # request_key с побайтно теми же аргументами (идемпотентность LidFly).
                try:
                    result = self._resolve(c, {}, args)
                except PublisherError:
                    result = None
                if result:
                    self._store(result_path, result)
                    return self.confirmed_id(result)
            else:
                if publish_date < datetime.now(UTC) + timedelta(minutes=5):
                    raise PublisherError("LidFly: требуется будущий слот минимум через 5 минут")
                args = {**self._scope(c, group_id), "request_key": "vkgroup-"+fingerprint,
                        "message": text, "publish_date": int(publish_date.timestamp()), "images": []}
                for p in images:
                    if p.stat().st_size > 5_000_000:
                        raise PublisherError("Изображение превышает лимит LidFly 5 МБ")
                    upload = self._write(c, "vk_social_request_image_upload", {"filename": p.name})
                    url = upload["upload_url"]
                    from urllib.parse import urlparse
                    parsed = urlparse(url)
                    if parsed.scheme != "https" or parsed.hostname != "lidfly.ru":
                        raise PublisherError("LidFly вернул неожиданный адрес загрузки")
                    with httpx.Client(timeout=90, follow_redirects=False) as http:
                        response = http.put(url, content=p.read_bytes(), headers={"Content-Type": "image/png"})
                        if not response.is_success:
                            raise PublisherError(f"LidFly: загрузка HTTP {response.status_code}")
                    args["images"].append({"uploaded_image_id": upload["uploaded_image_id"]})
                self._store(journal, args)
            result = self._write(c, "vk_social_create_post", args)
            # Не повторяем неизвестный исход с новым ключом или другим содержимым.
            self._store(result_path, result)
            if result.get("outcome", result.get("status")) != "confirmed_success":
                result = self._resolve(c, result, args)
            self._store(result_path, result)
            return self.confirmed_id(result)

    def delete_post(self, group_id, post_id):
        with self._client() as c:
            self._write(c, "vk_social_delete_post", {**self._scope(c, group_id), "post_id": post_id})
