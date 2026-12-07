from app.main import main


def test_plan_day_without_token_runs_as_dry_run(capsys, monkeypatch, tmp_path):
    import app.main as m
    from app.pipeline.models import Post

    monkeypatch.delenv("VK_USER_TOKEN", raising=False)
    monkeypatch.setattr("app.main.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr("app.main._init_logging", lambda: None)
    monkeypatch.setattr("app.runtime.LOCK_PATH", tmp_path / "l.lock")
    monkeypatch.setattr("app.tg.state.STATE_PATH", tmp_path / "s.json")
    from app.config import Settings

    monkeypatch.setattr("app.main.load_settings", lambda: Settings(publisher="api"))
    seen = {}

    def fake_plan(**kw):
        seen.update(kw)
        return [("cars", Post(group="cars", text="t"))]

    sent = []
    monkeypatch.setattr("app.pipeline.run.plan_day", fake_plan)
    monkeypatch.setattr(m, "_notify", lambda results, groups, dry_run, explicit: seen.update(notify_dry=dry_run))
    monkeypatch.setattr(m, "_plan_alert", sent.append)
    monkeypatch.setattr("app.images.textcheck.ClaudeTextChecker", lambda: None)
    assert main(["plan-day", "--group", "cars"]) == 0
    assert seen["dry_run"] is True and seen["notify_dry"] is True
    assert "dry-run" in capsys.readouterr().out
    assert "DRY-RUN (VK_USER_TOKEN не задан)" in sent[0]


def test_run_bot_without_token_is_clear(capsys, monkeypatch):
    monkeypatch.setattr("app.main._init_logging", lambda: None)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr("app.tg.notify.load_dotenv", lambda *a, **k: None)
    assert main(["run-bot"]) == 1
    out = capsys.readouterr().out
    assert "TELEGRAM_BOT_TOKEN" in out and "SETUP_TELEGRAM.md" in out


def test_doctor_runs(capsys):
    assert main(["doctor"]) in (0, 1)
    assert "codex" in capsys.readouterr().out
