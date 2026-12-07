"""Автозапуск: lock, таймаут, защита от повторов, plist из шаблонов, doctor, итоговый отчёт."""

import multiprocessing
import plistlib
import signal
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import app.main as m
from app import launchd
from app.config import Settings
from app.pipeline.models import NothingToPost, Post
from app.runtime import (
    AlreadyRunning,
    RunTimeout,
    build_summary,
    next_wake,
    run_deadline,
    run_lock,
    scheduled_skip_reason,
)
from app.tg import state

TZ = "Europe/Moscow"


# ---- lock ----
def _hold_lock(path, ready, release):
    with run_lock(Path(path)):
        ready.set()
        release.wait(10)


def test_lock_blocks_second_process_and_releases(tmp_path):
    lock = tmp_path / "x.lock"
    ready, release = multiprocessing.Event(), multiprocessing.Event()
    proc = multiprocessing.Process(target=_hold_lock, args=(str(lock), ready, release))
    proc.start()
    try:
        assert ready.wait(10)
        with pytest.raises(AlreadyRunning), run_lock(lock):
            pass
    finally:
        release.set()
        proc.join(10)
    with run_lock(lock):  # после выхода держателя lock свободен
        pass


def test_lock_same_process_twice_fails(tmp_path):
    with run_lock(tmp_path / "a.lock"), pytest.raises(AlreadyRunning), run_lock(tmp_path / "a.lock"):
        pass


# ---- таймаут ----
def test_deadline_raises_not_swallowed_by_except_exception():
    with pytest.raises(RunTimeout), run_deadline(0.2):
        try:
            time.sleep(2)
        except Exception:  # noqa: BLE001 — как в plan_day: RunTimeout сюда попадать не должен
            pytest.fail("RunTimeout проглочен")
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0  # таймер снят


def test_deadline_not_triggered():
    with run_deadline(5):
        pass


# ---- защита от повторного запуска ----
def at(h, mi, day=4):
    # Москва = UTC+3
    return datetime(2026, 11, day, h - 3, mi, tzinfo=UTC)


def test_scheduled_too_early_and_ok_and_done():
    assert "рано" in scheduled_skip_reason(at(4, 0), TZ, "05:30", {})
    assert scheduled_skip_reason(at(5, 30), TZ, "05:30", {}) is None
    assert scheduled_skip_reason(at(9, 0), TZ, "05:30", {"scheduled_day": "2026-11-03"}) is None
    assert "уже выполнен" in scheduled_skip_reason(at(9, 0), TZ, "05:30", {"scheduled_day": "2026-11-04"})


def test_mark_scheduled_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    state.mark_scheduled("2026-11-04", p)
    assert scheduled_skip_reason(at(10, 0), TZ, "05:30", state.read_state(p))


def _patch_plan(monkeypatch, tmp_path, results):
    monkeypatch.setattr("app.main.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr("app.main._init_logging", lambda: None)
    monkeypatch.setattr("app.runtime.LOCK_PATH", tmp_path / "l.lock")
    monkeypatch.setattr("app.tg.state.STATE_PATH", tmp_path / "s.json")
    monkeypatch.setattr("app.images.textcheck.ClaudeTextChecker", lambda: None)
    monkeypatch.setattr(m, "_notify", lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(m, "_plan_alert", lambda text, **kw: sent.append(text))
    calls = []

    def fake(**kw):
        calls.append(kw)
        if isinstance(results, BaseException):
            raise results
        return results

    monkeypatch.setattr("app.pipeline.run.plan_day", fake)
    return calls, sent


def test_scheduled_run_marks_day_and_second_run_skips(monkeypatch, tmp_path, capsys):
    calls, _ = _patch_plan(monkeypatch, tmp_path, [("cars", Post(group="cars", text="t", status="ready"))])
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    monkeypatch.setattr("app.runtime.scheduled_skip_reason", lambda *a, **k: None)
    assert m.main(["plan-day", "--scheduled"]) == 0
    assert len(calls) == 1 and state.read_state(tmp_path / "s.json")["scheduled_day"]
    monkeypatch.undo()
    # второй запуск в тот же день: пропуск без вызова конвейера
    calls2, _ = _patch_plan(monkeypatch, tmp_path, [])
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    monkeypatch.setattr(m, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: at(12, 0))}))
    state.mark_scheduled("2026-11-04", tmp_path / "s.json")
    assert m.main(["plan-day", "--scheduled"]) == 0
    assert calls2 == [] and "пропущен" in capsys.readouterr().out


def test_paused_skips(monkeypatch, tmp_path, capsys):
    calls, _ = _patch_plan(monkeypatch, tmp_path, [])
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    state.set_paused(True, tmp_path / "s.json")
    assert m.main(["plan-day"]) == 0
    assert calls == [] and "паузе" in capsys.readouterr().out


def test_locked_returns_tempfail(monkeypatch, tmp_path):
    calls, _ = _patch_plan(monkeypatch, tmp_path, [])
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    with run_lock(tmp_path / "l.lock"):
        assert m.main(["plan-day"]) == 75
    assert calls == []


def test_crash_alerts_and_returns_1(monkeypatch, tmp_path):
    _, sent = _patch_plan(monkeypatch, tmp_path, RuntimeError("бум"))
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    assert m.main(["plan-day"]) == 1
    assert "упал" in sent[0] and "бум" in sent[0]
    assert state.read_state(tmp_path / "s.json")["last_run"]["failed"] == 1


def test_timeout_alerts_and_returns_1(monkeypatch, tmp_path):
    _, sent = _patch_plan(monkeypatch, tmp_path, RunTimeout("прогон превысил таймаут 90 мин"))
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    assert m.main(["plan-day"]) == 1
    assert "прерван" in sent[0]


def test_failure_in_group_returns_1_skip_does_not(monkeypatch, tmp_path):
    _patch_plan(monkeypatch, tmp_path, [("cars", NothingToPost("нет новостей"))])
    monkeypatch.setenv("VK_USER_TOKEN", "x")
    assert m.main(["plan-day"]) == 0
    _patch_plan(monkeypatch, tmp_path, [("cars", ValueError("плохо"))])
    assert m.main(["plan-day"]) == 1


def test_scheduled_skip_keeps_retrying_and_summary_key_ignores_duration(monkeypatch, tmp_path):
    results = [("cards", Post(group="cards", text="t", status="scheduled")),
               ("healthy-living", NothingToPost("нет свежих новостей"))]
    calls, _ = _patch_plan(monkeypatch, tmp_path, results)
    monkeypatch.setattr(m, "load_settings", lambda: Settings(publisher="lidfly"))
    monkeypatch.setattr("app.runtime.scheduled_skip_reason", lambda *a, **kw: None)
    sent = []
    monkeypatch.setattr(m, "_plan_alert", lambda text, **kw: sent.append(kw))
    assert m.main(["plan-day", "--scheduled"]) == 0
    assert "scheduled_day" not in state.read_state(tmp_path / "s.json")
    results[1] = ("healthy-living", NothingToPost("нет свежих новостей (собрано 131)"))
    assert m.main(["plan-day", "--scheduled"]) == 0
    assert len(calls) == 2 and sent[0]["receipt_key"] == sent[1]["receipt_key"]
    results[1] = ("healthy-living", Post(group="healthy-living", text="new", status="scheduled"))
    assert m.main(["plan-day", "--scheduled"]) == 0
    assert state.read_state(tmp_path / "s.json")["scheduled_day"]
    assert sent[2]["receipt_key"] != sent[1]["receipt_key"]


# ---- отчёт ----
def test_summary_lists_groups_skips_errors():
    post = Post(group="cars", text="t", publish_date=at(9, 0), status="scheduled")
    text = build_summary([("cars", post), ("it", NothingToPost("все новости уже были")),
                          ("humor", RuntimeError("fail"))], dry_run=False, elapsed=754, exit_code=1)
    assert "12 мин 34 с" in text and "Запланировано: 1 из 3" in text
    assert "cars: 1 — 04.11 09:00" in text
    assert "it: все новости уже были" in text and "humor: RuntimeError: fail" in text


def test_summary_dry_run_reason():
    text = build_summary([], dry_run=True, elapsed=5, dry_reason="VK_USER_TOKEN не задан")
    assert "DRY-RUN (VK_USER_TOKEN не задан)" in text and "превью" in text


def test_next_wake():
    assert next_wake("05:30") == "05:20:00"
    assert next_wake("00:05") == "23:55:00"


# ---- plist ----
@pytest.mark.parametrize("kind", ["bot", "plan"])
def test_render_valid_plist(kind):
    text = launchd.render(kind, project_dir=Path("/p/vk group"), uv="/h/.local/bin/uv",
                          path_env="/h/.local/bin:/usr/bin", home=Path("/h"), plan_time="05:30",
                          log_dir=Path("/h/Library/Logs/vk-group"))
    d = plistlib.loads(text.encode())
    assert d["Label"] == f"ru.vkgroup.{kind}"
    assert d["ProgramArguments"][-1 if kind == "plan" else -2:][0] in ("--scheduled", "app.main")
    assert d["WorkingDirectory"] == "/p/vk group"
    assert d["EnvironmentVariables"]["PATH"].startswith("/h/.local/bin")
    assert "/h/.local/bin/uv" in d["ProgramArguments"]
    assert d["StandardOutPath"].startswith("/h/Library/Logs/vk-group/")
    if kind == "bot":
        assert d["RunAtLoad"] is True and d["KeepAlive"] is True and d["ThrottleInterval"] >= 30
    else:
        assert d["StartCalendarInterval"] == {"Hour": 5, "Minute": 30}
        assert d["ProgramArguments"][:2] == ["/usr/bin/caffeinate", "-i"]
        assert "plan-day" in d["ProgramArguments"] and "--scheduled" in d["ProgramArguments"]
        assert d["RunAtLoad"] is True
        assert d["StartInterval"] == 600


def test_render_no_catch_up_and_escape():
    text = launchd.render("plan", uv="/u&v", path_env="/a", home=Path("/h"), plan_time="07:05",
                          catch_up=False)
    d = plistlib.loads(text.encode())
    assert d["RunAtLoad"] is False and d["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    assert "/u&v" in d["ProgramArguments"]


def test_build_path_env_dedup():
    p = launchd.build_path_env(["/h/.local/bin/uv", "/h/.local/bin/claude", None, "/opt/homebrew/bin/x"])
    parts = p.split(":")
    assert parts[:2] == ["/h/.local/bin", "/opt/homebrew/bin"] and len(parts) == len(set(parts))


def test_agent_status_parsing(tmp_path):
    (tmp_path / "ru.vkgroup.bot.plist").write_text("x")

    class R:
        returncode, stdout = 0, '{\n\t"PID" = 4242;\n\t"LastExitStatus" = 0;\n};'

    st = launchd.agent_status("bot", run=lambda *a, **k: R(), directory=tmp_path)
    assert st["installed"] and st["loaded"] and st["pid"] == 4242 and st["last_exit"] == 0

    class NotLoaded:
        returncode, stdout = 113, ""

    st = launchd.agent_status("plan", run=lambda *a, **k: NotLoaded(), directory=tmp_path)
    assert not st["installed"] and not st["loaded"]


# ---- doctor ----
def test_agent_status_falls_back_to_gui_domain(tmp_path):
    calls = []

    def run(args, **kwargs):
        from subprocess import CompletedProcess

        calls.append(args)
        if args[1] == "list":
            return CompletedProcess(args, 1, "")
        return CompletedProcess(args, 0, "\tpid = 42\n\tlast exit code = 1\n")

    status = launchd.agent_status("bot", run=run, directory=tmp_path)
    assert status["loaded"] and status["pid"] == 42 and status["last_exit"] == 1
    assert calls[-1][1] == "print" and calls[-1][2].startswith("gui/")


def test_describe_last_run():
    st = {"last_run": {"at": "2026-11-04T02:30:00+00:00", "ok": 4, "failed": 1, "dry_run": False}}
    fresh, text = m.describe_last_run(st, now=datetime(2026, 11, 4, 12, 0, tzinfo=UTC), tz=TZ)
    assert fresh and "05:30" in text and "успешно 4" in text
    fresh, _ = m.describe_last_run(st, now=datetime(2026, 11, 7, 12, 0, tzinfo=UTC), tz=TZ)
    assert not fresh
    assert m.describe_last_run({}, tz=TZ)[0] is False


def test_launchd_checks_states():
    none = {"installed": False, "loaded": False, "pid": None, "last_exit": None}
    rows = m.launchd_checks(lambda k: none, lambda: False)
    assert [r[0] for r in rows] == ["WARN"] * 3 and "install_launchd.sh" in rows[0][2]
    good = {"installed": True, "loaded": True, "pid": 7, "last_exit": 0}
    rows = m.launchd_checks(lambda k: good, lambda: False)
    assert [r[0].strip() for r in rows] == ["OK"] * 3 and "pid 7" in rows[1][2]


def test_doctor_prints_launchd_and_last_run(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "_which", lambda tool: tool)
    (tmp_path / ".env").write_text("TELEGRAM_BOT_TOKEN=fixture\nTELEGRAM_ADMIN_ID=1\n")
    monkeypatch.setattr(m, "launchd_checks", lambda: [("WARN", "launchd ru.vkgroup.bot", "не установлен")])
    monkeypatch.setattr("app.tg.state.read_state", lambda *a: {})
    m.run_doctor()
    out = capsys.readouterr().out
    assert "ru.vkgroup.bot" in out and "последний прогон" in out
    assert "есть предупреждения" in out and "Итог: всё в порядке" not in out


def test_trim_launchd_logs(tmp_path):
    from app.logging_setup import trim_launchd_logs

    big = tmp_path / "launchd-plan.log"
    big.write_bytes(b"x" * 100)
    trim_launchd_logs(tmp_path, max_bytes=50)
    assert big.read_bytes() == b"" and (tmp_path / "launchd-plan.log.1").read_bytes() == b"x" * 100
