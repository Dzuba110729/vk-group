"""Stdio MCP-мост для Codex. Ключ загружается из .env и не попадает в конфиг Codex."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.integrations.lidfly import LidFlyClient, LidFlyError


def serve():
    with LidFlyClient() as client:
        for line in sys.stdin:
            message = None
            try:
                message = json.loads(line)
                if "id" not in message:
                    continue
                method = message.get("method")
                params = message.get("params", {})
                if method == "initialize":
                    result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                              "capabilities": {"tools": {}},
                              "serverInfo": {"name": "vk-group-lidfly", "version": "0.1.0"},
                              "instructions": "LidFly подключён только для чтения. "
                                              "Публикация и изменения отключены пользователем."}
                elif method == "ping":
                    result = {}
                elif method == "tools/list":
                    result = client.list_tools()
                elif method == "tools/call":
                    result = client.call(params["name"], params.get("arguments"))
                else:
                    raise LidFlyError("Метод не поддерживается")
                response = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            except (LidFlyError, ValueError, KeyError) as e:
                response = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                            "error": {"code": -32602, "message": str(e)}}
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        serve()
    except LidFlyError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
