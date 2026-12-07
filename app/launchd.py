"""LaunchAgent'ы: генерация plist из шаблонов launchd/ и статус для doctor.

CLI (используется scripts/install_launchd.sh):
    python -m app.launchd render bot|plan [--no-catch-up]
    python -m app.launchd wake-time
"""

import argparse
import os
import plistlib
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape

from app.config import ROOT, load_settings
from app.runtime import next_wake

LABELS = {"bot": "ru.vkgroup.bot", "plan": "ru.vkgroup.plan"}
TEMPLATES = ROOT / "launchd"
SYSTEM_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]


def agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def launchd_log_dir() -> Path:
    """stdout/stderr агентов: вне ~/Documents (macOS не даёт launchd писать в защищённые папки)."""
    return Path.home() / "Library" / "Logs" / "vk-group"


def plist_path(kind: str) -> Path:
    return agents_dir() / f"{LABELS[kind]}.plist"


def find_tool(name: str) -> str | None:
    from app.tool_paths import find_tool as lookup

    return lookup(name)


def build_path_env(tools: list[str | None]) -> str:
    """PATH для launchd (он не наследует PATH из шелла): папки найденных утилит + системные."""
    dirs: list[str] = []
    for t in tools:
        d = str(Path(t).parent) if t else ""
        if d and d not in dirs:
            dirs.append(d)
    return ":".join(dirs + [d for d in SYSTEM_PATH if d not in dirs])


def render(kind: str, *, project_dir: Path = ROOT, uv: str, path_env: str, home: Path,
           plan_time: str, catch_up: bool = True, log_dir: Path | None = None) -> str:
    """Заполняет шаблон и проверяет, что получился валидный plist."""
    hh, mm = plan_time.split(":")
    values = {
        "UV": uv, "LOG_DIR": str(log_dir or launchd_log_dir()), "PROJECT_DIR": str(project_dir), "PATH": path_env, "HOME": str(home),
        "HOUR": str(int(hh)), "MINUTE": str(int(mm)), "RUN_AT_LOAD": "true" if catch_up else "false",
    }
    text = (TEMPLATES / f"{LABELS[kind]}.plist.template").read_text(encoding="utf-8")
    for key, val in values.items():
        text = text.replace(f"@{key}@", escape(val))
    if left := re.findall(r"@[A-Z_]+@", text):
        raise ValueError(f"в шаблоне остались незаполненные поля: {left}")
    plistlib.loads(text.encode("utf-8"))  # бросит ошибку, если XML невалиден
    return text


def agent_status(kind: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 directory: Path | None = None) -> dict:
    """installed — plist на месте; loaded — launchd знает задачу; pid — запущена сейчас."""
    label = LABELS[kind]
    path = (directory or agents_dir()) / f"{label}.plist"
    info: dict = {"label": label, "installed": path.is_file(), "loaded": False, "pid": None,
                  "last_exit": None}
    try:
        res = run(["launchctl", "list", label], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return info
    if res.returncode == 0:
        info["loaded"] = True
        if m := re.search(r'"PID"\s*=\s*(\d+);', res.stdout):
            info["pid"] = int(m.group(1))
        if m := re.search(r'"LastExitStatus"\s*=\s*(-?\d+);', res.stdout):
            info["last_exit"] = int(m.group(1))
    else:
        # Codex может находиться в другом bootstrap namespace; GUI-домен явный.
        try:
            res = run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                      capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return info
        if res.returncode == 0:
            info["loaded"] = True
            if m := re.search(r"^\s*pid = (\d+)", res.stdout, re.MULTILINE):
                info["pid"] = int(m.group(1))
            if m := re.search(r"^\s*last exit code = (-?\d+)", res.stdout, re.MULTILINE):
                info["last_exit"] = int(m.group(1))
    return info


def bot_process_alive(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    """Запасная проверка: бот мог быть запущен вручную, не через launchd."""
    try:
        res = run(["pgrep", "-f", "app.main run-bot"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="app.launchd")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render")
    r.add_argument("kind", choices=list(LABELS))
    r.add_argument("--no-catch-up", action="store_true", help="plan: не запускать при загрузке агента")
    sub.add_parser("wake-time")
    sub.add_parser("log-dir")
    args = p.parse_args(argv)
    plan_time = load_settings().schedule.plan_time
    if args.cmd == "log-dir":
        print(launchd_log_dir())
        return 0
    if args.cmd == "wake-time":
        print(next_wake(plan_time))
        return 0
    uv = find_tool("uv")
    if not uv:
        print("uv не найден (ожидается в PATH или ~/.local/bin/uv)", file=sys.stderr)
        return 1
    path_env = build_path_env([uv, find_tool("codex"), find_tool("claude"), find_tool("mflux-generate")])
    print(render(args.kind, uv=uv, path_env=path_env, home=Path.home(), plan_time=plan_time,
                 catch_up=not args.no_catch_up), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
