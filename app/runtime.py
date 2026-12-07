"""Надёжность прогона: файловый lock, общий таймаут, защита от повторов, итоговый отчёт."""

import fcntl
import os
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import ROOT
from app.pipeline.models import NothingToPost, Post

LOCK_PATH = ROOT / "data" / "plan-day.lock"
EX_TEMPFAIL = 75  # код возврата «уже идёт другой прогон»


class AlreadyRunning(Exception):
    """Другой plan-day уже выполняется (держит lock)."""


class RunTimeout(BaseException):
    """Прогон превысил общий таймаут. BaseException: не должен проглатываться `except Exception`."""


@contextmanager
def run_lock(path: Path | None = None) -> Iterator[None]:
    """Эксклюзивный flock: снимается сам при падении процесса, «протухших» lock не бывает."""
    path = path or LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = os.pread(fd, 64, 0).decode("utf-8", "ignore").strip()
            raise AlreadyRunning(f"другой прогон уже идёт (pid {holder or '?'})") from None
        os.ftruncate(fd, 0)
        os.pwrite(fd, str(os.getpid()).encode(), 0)
        yield
    finally:
        os.close(fd)  # закрытие дескриптора снимает flock


@contextmanager
def run_deadline(seconds: float) -> Iterator[None]:
    """Бросает RunTimeout через `seconds` (SIGALRM; только в главном потоке)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_alarm(signum, frame):
        raise RunTimeout(f"прогон превысил таймаут {seconds / 60:.0f} мин")

    old = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def local_day(now: datetime, tz: str) -> str:
    return now.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d")


def scheduled_skip_reason(now: datetime, tz: str, plan_time: str, state: dict[str, Any]) -> str | None:
    """Почему плановый (--scheduled) запуск нужно пропустить; None — можно работать.

    launchd запускает задачу и в 05:30, и при входе в систему (догоняем пропущенное), поэтому:
    раньше plan_time ещё рано, а в один день плановый прогон выполняется один раз.
    """
    local = now.astimezone(ZoneInfo(tz))
    hh, mm = map(int, plan_time.split(":"))
    if (local.hour, local.minute) < (hh, mm):
        return f"ещё рано: плановое время {plan_time} ({tz}), сейчас {local:%H:%M}"
    if state.get("scheduled_day") == local.strftime("%Y-%m-%d"):
        return f"плановый прогон за {local:%Y-%m-%d} уже выполнен"
    return None


def fmt_duration(sec: float) -> str:
    sec = int(sec)
    m, s = divmod(sec, 60)
    return f"{m} мин {s:02d} с" if m else f"{s} с"


def build_summary(results: list[tuple[str, Post | Exception]], *, dry_run: bool, elapsed: float,
                  tz: str = "Europe/Moscow", dry_reason: str = "", exit_code: int = 0,
                  preparation: bool = False) -> str:
    """Итоговый отчёт прогона: запланировано по группам, пропущено (почему), ошибки, время."""
    ok = [(k, r) for k, r in results if isinstance(r, Post)
          and (dry_run or r.status in ("scheduled", "ready"))]
    pending = [(k, r) for k, r in results if isinstance(r, Post) and r.status == "pending_browser"]
    rejected = [(k, r) for k, r in results if isinstance(r, Post) and r.status in ("failed", "expired")]
    skipped = [(k, r) for k, r in results if isinstance(r, NothingToPost)]
    failed = [(k, r) for k, r in results if isinstance(r, Exception) and not isinstance(r, NothingToPost)]
    mode = f"DRY-RUN ({dry_reason})" if dry_run and dry_reason else "DRY-RUN" if dry_run else "отложка ВК"
    if preparation and not dry_run:
        mode = "локальная подготовка для LidFly, без публикации"
    head = "📋 Прогон plan-day завершён" if exit_code == 0 else "⚠️ Прогон plan-day завершён с ошибками"
    lines = [f"{head} за {fmt_duration(elapsed)}", f"Режим: {mode}", ""]
    verb = "Подготовлено (превью)" if dry_run else "Подготовлено" if preparation else "Запланировано"
    lines.append(f"✅ {verb}: {len(ok)} из {len(results)}")
    by_group: dict[str, list[str]] = {}
    for key, post in ok:
        slot = post.publish_date.astimezone(ZoneInfo(tz)).strftime("%d.%m %H:%M") if post.publish_date else "без слота"
        by_group.setdefault(post.group or key, []).append(slot)
    for key, slots in by_group.items():
        lines.append(f"  • {key}: {len(slots)} — {', '.join(slots)}")
    if skipped:
        lines.append(f"⏭ Пропущено: {len(skipped)}")
        lines += [f"  • {k}: {str(e) or 'нет подходящих кандидатов'}"[:200] for k, e in skipped]
    if failed:
        lines.append(f"❌ Ошибки: {len(failed)}")
        lines += [f"  • {k}: {type(e).__name__}: {e}"[:200] for k, e in failed]
    if pending:
        lines.append(f"⏳ Ожидают отправки: {len(pending)}")
    if rejected:
        lines.append("❌ Не отправлены: " + ", ".join(f"{k}: {p.status}" for k, p in rejected))
    return "\n".join(lines)


def next_wake(plan_time: str, lead_min: int = 10) -> str:
    """Время для `pmset repeat wakeorpoweron`: на lead_min минут раньше планирования (HH:MM:SS)."""
    hh, mm = map(int, plan_time.split(":"))
    t = datetime(2000, 1, 1, hh, mm) - timedelta(minutes=lead_min)
    return t.strftime("%H:%M:00")
