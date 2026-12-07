"""Очередь браузерной публикации: идемпотентная отправка и повтор после проверки/сбоя (/retry)."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import GroupConfig, Settings
from app.db import (
    init_db,
    queue_add,
    queue_pending,
    queue_update,
    set_vk_id_by_slot,
)
from app.vk.publisher import (
    BrowserUnavailable,
    NeedsHuman,
    Publisher,
    PublisherError,
    RunBudgetExceeded,
)

log = logging.getLogger(__name__)

MIN_LEAD = timedelta(minutes=5)
HUMAN_MSG = ("🧩 ВК просит проверку (или вход в аккаунт). Откройте Chrome, пройдите проверку сами "
             "и нажмите /retry — посты ждут в очереди.")
UNAVAILABLE_MSG = ("🌐 Не удалось управлять Chrome (не запущен или расширение Claude in Chrome не подключено). "
                   "Откройте Chrome с расширением, войдите в ВК и нажмите /retry; иначе повторю при "
                   "следующем прогоне.")


@dataclass
class Outcome:
    state: str  # scheduled | pending | expired | failed
    kind: str = ""  # needs_human | unavailable | limit | error | ""
    message: str = ""
    vk_post_id: int = 0


@dataclass
class RetryReport:
    done: int = 0
    pending: int = 0
    expired: int = 0
    failed: int = 0
    kind: str = ""
    lines: list[str] = field(default_factory=list)

    def text(self) -> str:
        head = (f"Очередь: опубликовано {self.done}, ждут {self.pending}, "
                f"просрочено {self.expired}, ошибок {self.failed}.")
        alert = {"needs_human": HUMAN_MSG, "unavailable": UNAVAILABLE_MSG}.get(self.kind, "")
        return "\n".join([head, *self.lines, alert]).strip()


def _try(db: Path, row: dict, publisher: Publisher, now: datetime, max_attempts: int) -> Outcome:
    """Одна попытка отправки строки очереди; обновляет её статус в db."""
    if row["publish_date"] < (now + MIN_LEAD).timestamp():
        queue_update(db, row["id"], status="expired", error="время публикации прошло")
        return Outcome("expired", message="время публикации прошло")
    when = datetime.fromtimestamp(row["publish_date"], tz=UTC)
    gid = row["_gid"]
    if not gid:
        queue_update(db, row["id"], status="failed", error="у группы нет id")
        return Outcome("failed", "error", "у группы нет id в config/groups.yaml")
    try:
        post_id = publisher.schedule_post(gid, row["text"], [row["image_path"]] if row["image_path"] else [],
                                          when)
    except NeedsHuman as e:
        queue_update(db, row["id"], error=f"needs_human: {e}", attempt=True)
        return Outcome("pending", "needs_human", str(e))
    except BrowserUnavailable as e:
        queue_update(db, row["id"], error=f"unavailable: {e}", attempt=True)
        return Outcome("pending", "unavailable", str(e))
    except RunBudgetExceeded as e:
        return Outcome("pending", "limit", str(e))  # не ошибка: просто дойдёт в следующий раз
    except (PublisherError, OSError, ValueError) as e:
        queue_update(db, row["id"], error=str(e), attempt=True)
        if row["attempts"] + 1 >= max_attempts:
            queue_update(db, row["id"], status="failed")
            return Outcome("failed", "error", str(e))
        return Outcome("pending", "error", str(e))
    queue_update(db, row["id"], status="scheduled", vk_post_id=post_id or None, error="")
    return Outcome("scheduled", vk_post_id=post_id)


def submit(db: Path, group: GroupConfig, text: str, image_path: Path | None, when: datetime,
           publisher: Publisher, settings: Settings, now: datetime | None = None) -> Outcome:
    """Кладёт пост в очередь и сразу пробует отправить. Тот же текст дважды не уйдёт."""
    now = now or datetime.now(UTC)
    init_db(db)
    row = queue_add(db, group.key, text, str(image_path) if image_path else None, int(when.timestamp()))
    if row["status"] == "scheduled":  # уже опубликован раньше — дубль
        return Outcome("scheduled", message="уже в отложке", vk_post_id=row["vk_post_id"] or 0)
    row["_gid"] = abs(group.id)
    return _try(db, row, publisher, now, settings.browser.max_attempts)


def retry_pending(db: Path, publisher: Publisher, settings: Settings, groups: list[GroupConfig],
                  now: datetime | None = None) -> RetryReport:
    """Повторяет всю очередь по порядку. На проверке/недоступности Chrome останавливается."""
    now = now or datetime.now(UTC)
    init_db(db)
    ids = {g.key: abs(g.id) for g in groups}
    rep = RetryReport()
    rows = queue_pending(db)
    for i, row in enumerate(rows):
        row["_gid"] = ids.get(row["group_key"], 0)
        out = _try(db, row, publisher, now, settings.browser.max_attempts)
        title = f"• {row['group_key']}: "
        if out.state == "scheduled":
            rep.done += 1
            if out.vk_post_id:
                set_vk_id_by_slot(db, row["group_key"], row["publish_date"], out.vk_post_id)
            rep.lines.append(title + "поставлен в отложку")
        elif out.state == "expired":
            rep.expired += 1
            rep.lines.append(title + "время публикации прошло, пропущен")
        elif out.state == "failed":
            rep.failed += 1
            rep.lines.append(title + f"ошибка: {out.message}"[:200])
        else:
            rep.kind = rep.kind or out.kind
            rep.pending += 1
            if out.kind in ("needs_human", "unavailable", "limit"):
                rep.pending += len(rows) - i - 1
                break
            rep.lines.append(title + f"не вышло ({out.message[:150]}), останется в очереди")
    return rep
