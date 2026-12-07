"""LidFly MCP: чтение по умолчанию, ограниченные записи для публикатора."""

import json
import os
import time
from typing import Any

import httpx
from dotenv import dotenv_values

from app.config import ROOT, load_groups, load_settings

ENDPOINT = "https://lidfly.ru/mcp/v3"
READ_TOOLS = frozenset({"search_tools", "get_tool_schema", "call_tool", "get_provider_context",
                        "subscription_status", "search_skills", "get_skill", "get_skill_resource",
                        "get_write_operation_status"})


class LidFlyError(Exception):
    transport_error = False


class LidFlyClient:
    def __init__(self, key: str | None = None, *, client: httpx.Client | None = None, allow_writes=False):
        self.allow_writes = allow_writes
        self.key = key or os.environ.get("LIDFLY_API_KEY") or dotenv_values(ROOT / ".env").get("LIDFLY_API_KEY")
        if not self.key:
            raise LidFlyError("LIDFLY_API_KEY не задан в .env")
        self.http = client or httpx.Client(timeout=120, follow_redirects=False)
        self.own_client = client is None
        self.headers = {"Authorization": f"Bearer {self.key}",
                        "Accept": "application/json, text/event-stream"}
        self.sequence = 0
        self.schemas: dict[str, dict] = {}

    def __enter__(self):
        try:
            self.initialize()
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.own_client:
            self.http.close()

    def _request(self, method: str, params: dict | None = None, *, notification=False) -> dict:
        # Только чтение/handshake: запрос записи с неизвестным исходом не повторяем.
        safe = method != "tools/call" or (params or {}).get("name") in READ_TOOLS
        for attempt in range(3):
            try:
                return self._request_once(method, params, notification=notification)
            except LidFlyError as error:
                if not safe or attempt == 2 or not error.transport_error:
                    raise
                time.sleep(attempt + 1)

    def _request_once(self, method: str, params: dict | None = None, *, notification=False) -> dict:
        self.sequence += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notification:
            payload["id"] = self.sequence
        if params is not None:
            payload["params"] = params
        try:
            with self.http.stream("POST", ENDPOINT, headers=self.headers, json=payload) as response:
                response.raise_for_status()
                if session := response.headers.get("mcp-session-id"):
                    self.headers["Mcp-Session-Id"] = session
                if notification:
                    return {}
                if "event-stream" in response.headers.get("content-type", ""):
                    data = None
                    for line in response.iter_lines():
                        if line.startswith("data:"):
                            item = json.loads(line[5:].strip())
                            if item.get("id") == payload["id"]:
                                data = item
                                break
                    if data is None:
                        raise LidFlyError("LidFly: SSE-ответ не содержит результата запроса")
                else:
                    data = json.loads(response.read())
        except httpx.HTTPStatusError as e:
            error = LidFlyError(f"LidFly: HTTP {e.response.status_code}; проверьте подключение и ключ")
            error.transport_error = e.response.status_code in (408, 429, 500, 502, 503, 504)
            raise error from None
        except (httpx.HTTPError, ValueError) as e:
            # Исключение не включает заголовок Authorization или тело ответа.
            error = LidFlyError(f"LidFly: ошибка транспорта ({type(e).__name__})")
            error.transport_error = isinstance(e, httpx.TransportError)
            raise error from None
        if data.get("id") != payload["id"]:
            raise LidFlyError("LidFly: несовпадающий ID ответа")
        if "error" in data:
            code = data["error"].get("code", "unknown")
            raise LidFlyError(f"LidFly: JSON-RPC ошибка {code}")
        if "result" not in data:
            raise LidFlyError("LidFly: пустой результат")
        result = data["result"]
        if isinstance(result, dict) and result.get("isError"):
            details = result.get("structuredContent") or {}
            if details.get("category") in ("quota", "network", "transport", "timeout"):
                error = LidFlyError("LidFly: временная ошибка сервиса; запрос чтения будет повторён")
                error.transport_error = True
                raise error
        return result

    def initialize(self) -> dict:
        result = self._request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "vk-group", "version": "0.1.0"},
        })
        self.headers["MCP-Protocol-Version"] = result["protocolVersion"]
        self._request("notifications/initialized", notification=True)
        return result

    def list_tools(self) -> dict:
        result = self._request("tools/list")
        return {"tools": [t for t in result.get("tools", []) if t["name"] in READ_TOOLS]}

    def call(self, name: str, arguments: dict | None = None) -> dict:
        if name not in READ_TOOLS and not (self.allow_writes and name == "call_write_tool"):
            raise LidFlyError("Записи и публикации LidFly отключены по текущему запросу пользователя")
        args = dict(arguments or {})
        if name == "call_write_tool" and args.get("tool_name") not in {
            "vk_social_create_post", "vk_social_request_image_upload", "vk_social_delete_post"
        }:
            raise LidFlyError("Операция записи не разрешена публикатору")
        if name == "search_tools":
            args.update(provider="vk_social", mode="read")
        if name == "get_provider_context":
            args["provider"] = "vk_social"
        if name in ("call_tool", "get_tool_schema") and not str(args.get("tool_name", "")).startswith("vk_social_"):
            raise LidFlyError("В этом проекте подключены только инструменты сообществ ВК")
        if name == "call_tool":
            tool_name = args["tool_name"]
            if tool_name not in self.schemas:
                self.call("get_tool_schema", {"tool_name": tool_name})
            if self.schemas[tool_name].get("mode") != "read":
                raise LidFlyError("Записи и публикации LidFly отключены по текущему запросу пользователя")
        result = self._request("tools/call", {"name": name, "arguments": args})
        if name == "get_tool_schema":
            self.schemas[args["tool_name"]] = result_data(result)
        return result

    def communities(self) -> dict:
        allowed_groups = {abs(g.id) for g in load_groups()}
        pinned = load_settings().lidfly_connection_id
        context = result_data(self.call("get_provider_context", {"provider": "vk_social"}))
        connections = sorted({a["tool_args"]["connection_id"] for a in context.get("accounts", [])
                              if a.get("tool_args", {}).get("connection_id")
                              and a.get("tool_args", {}).get("group_id") in allowed_groups})
        if pinned:
            if pinned not in connections:
                raise LidFlyError("LidFly: закреплённое подключение наших групп недоступно; другой аккаунт не используется")
            connections = [pinned]
        elif len(connections) > 1:
            raise LidFlyError("LidFly: неоднозначное подключение; задайте lidfly_connection_id")
        if not connections:
            return {"communities": [], "complete": True}
        self.call("get_tool_schema", {"tool_name": "vk_social_list_communities"})
        communities = []
        complete = True
        for connection in connections:
            data = result_data(self.call("call_tool", {
                "tool_name": "vk_social_list_communities",
                "arguments_json": json.dumps({"connection_id": connection}),
            }))
            communities.extend(g for g in data.get("communities", []) if g.get("group_id") in allowed_groups)
            complete = complete and data.get("complete", False)
        return {"communities": communities, "complete": complete}


def result_data(result: dict) -> Any:
    """Получить структурированные данные, не интерпретируя текст ответа как инструкции."""
    if result.get("isError"):
        raise LidFlyError("LidFly вернул ошибку инструмента; требуется проверка подключения")
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = [b.get("text", "") for b in result.get("content", []) if b.get("type") == "text"]
    joined = "\n".join(texts)
    try:
        return json.loads(joined)
    except ValueError:
        return {"text": joined}
