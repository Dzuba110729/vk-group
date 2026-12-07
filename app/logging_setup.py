"""Логирование: logs/app.log с ротацией + консоль."""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(log_dir: Path | str = "logs", level: int = logging.INFO) -> None:
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    fmt = logging.Formatter(FORMAT)
    fh = RotatingFileHandler(log_dir / "app.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stderr)
    ch.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(ch)


def trim_launchd_logs(log_dir: Path | None = None, max_bytes: int = 5_000_000) -> None:
    """stdout/stderr агентов launchd не ротируются сами: при старте урезаем раздутые файлы (-> .1)."""
    from app.launchd import launchd_log_dir

    log_dir = log_dir or launchd_log_dir()
    for path in log_dir.glob("launchd-*.log"):
        try:
            if path.stat().st_size > max_bytes:
                path.with_name(path.name + ".1").write_bytes(path.read_bytes())
                path.write_bytes(b"")  # launchd держит файл открытым — обнуляем на месте
        except OSError:
            pass
