"""Состояние бота и конвейера: data/state.json (пауза, последний прогон)."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import ROOT

log = logging.getLogger(__name__)

STATE_PATH = ROOT / "data" / "state.json"


def read_state(path: Path | None = None) -> dict[str, Any]:
    path = path or STATE_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _update(patch: dict[str, Any], path: Path | None) -> None:
    path = path or STATE_PATH
    state = read_state(path)
    state.update(patch)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def is_paused(path: Path | None = None) -> bool:
    return bool(read_state(path).get("paused"))


def set_paused(paused: bool, path: Path | None = None) -> None:
    _update({"paused": paused}, path)


def record_run(ok: int, failed: int, dry_run: bool, errors: list[str] | None = None,
               path: Path | None = None) -> None:
    _update({"last_run": {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ok": ok, "failed": failed, "dry_run": dry_run, "errors": (errors or [])[:5],
    }}, path)


def mark_scheduled(day: str, path: Path | None = None) -> None:
    """Плановый (launchd) прогон за этот день выполнен — повторно в тот же день не запускаем."""
    _update({"scheduled_day": day}, path)
