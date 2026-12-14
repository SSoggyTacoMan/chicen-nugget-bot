from datetime import UTC, datetime
from types import SimpleNamespace

from bot.db import Database
from bot.features import stats


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "stats.db"))
    db.init()
    return db


def test_format_stats_includes_optional_sections_only_when_present():
    base = {
        "members": 3,
        "joins_24h": 2,
        "joins_7d": 5,
        "leaves_24h": 1,
        "pending_access": 2,
        "approved_access": 4,
        "denied_access": 1,
        "open_polls": 1,
        "reminders": 3,
        "messages": 10,
        "notes": 2,
    }
    text = stats.format_stats(base)
    assert "*workspace stats*" in text
    assert "members tracked: *3*" in text
    assert "ai memory: *10* turns · *2* notes" in text
    assert "pending tasks" not in text
    assert "answer feedback" not in text

    with_optional = stats.format_stats({**base, "tasks": 4, "feedback": 7})
    assert "pending tasks: *4*" in with_optional
    assert "answer feedback: *7* rows" in with_optional


def test_format_uptime_handles_zero_minutes_hours_and_days(monkeypatch):
    assert stats.format_uptime(0) == "just now"
    monkeypatch.setattr(stats.time, "time", lambda: 1_000_000)
    assert stats.format_uptime(1_000_000 - 30) == "0m"
    assert stats.format_uptime(1_000_000 - 90 * 60) == "1h 30m"
    assert stats.format_uptime(1_000_000 - (2 * 86400 + 3 * 3600 + 4 * 60)) == "2d 3h 4m"


def test_get_git_commit_reads_refs_packed_refs_and_detached_head(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)

    assert stats.get_git_commit(tmp_path) == "unknown"

    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "refs" / "heads" / "main").write_text("abcdef1234567890\n", encoding="utf-8")
    assert stats.get_git_commit(tmp_path) == "abcdef1"

    (git / "refs" / "heads" / "main").unlink()
    (git / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled\nfedcba9876543210 refs/heads/main\n",
        encoding="utf-8",
    )
    assert stats.get_git_commit(tmp_path) == "fedcba9"

    (git / "HEAD").write_text("0123456789abcdef\n", encoding="utf-8")
    assert stats.get_git_commit(tmp_path) == "0123456"

    monkeypatch.setenv("GIT_COMMIT", "envsha")
    (git / "HEAD").unlink()
    assert stats.get_git_commit(tmp_path) == "envsha"


def test_process_rss_is_a_non_negative_number():
    assert stats.get_process_rss_mb() >= 0


def test_collect_and_format_system_diagnostics(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "bot.db"
    db_path.write_text("x" * 2048, encoding="utf-8")
    settings = SimpleNamespace(
        bot_name="nugget",
        data_dir=data_dir,
        db_path=db_path,
    )
    info = stats.collect_system_diagnostics(settings, _db(tmp_path), started_at=0)
    assert info["bot_name"] == "nugget"
    assert info["uptime"] == "just now"
    assert info["db_size_kb"] >= 2
    assert info["python_version"].startswith("Python ")
    assert isinstance(info["threads"], int)

    text = stats.format_system_diagnostics(info)
    assert "*nugget: system diagnostics*" in text
    assert "load avg (1, 5, 15m):" in text
    assert "database:" in text
    assert "git commit:" in text


def test_build_digest_lists_pending_requests_and_upcoming_reminders(tmp_path):
    db = _db(tmp_path)
    request_id = db.create_access_request("U1", "please let me in")
    db.add_reminder(
        user_id="U1",
        target="dm:U1",
        text="stretch",
        next_run=datetime.now(UTC),
        recurrence=None,
    )
    settings = SimpleNamespace(bot_name="nugget")
    text = stats.build_digest(db, settings, UTC)
    assert "*good morning - nugget daily digest*" in text
    assert f"`#{request_id}` <@U1>: please let me in" in text
    assert "next reminders:" in text
    assert "stretch" in text


def test_build_digest_omits_empty_sections(tmp_path):
    db = _db(tmp_path)
    text = stats.build_digest(db, SimpleNamespace(bot_name="nugget"), UTC)
    assert "pending requests:" not in text
    assert "next reminders:" not in text


def test_build_digest_escapes_request_reasons_and_reminder_bodies(tmp_path):
    from datetime import datetime, timezone

    from bot.db import Database
    from bot.features.stats import build_digest
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    db = Database(str(tmp_path / "stats.db"))
    db.init()
    db.create_access_request("U9", "please <@U999> <!channel> let me in")
    db.add_reminder("U_OWNER", "dm:U_OWNER", "call <!here> about <@U888>", datetime(2030, 1, 1, tzinfo=timezone.utc), None)
    settings = SimpleNamespace(bot_name="nugget")
    out = build_digest(db, settings, ZoneInfo("UTC"))
    assert "<@U999>" not in out and "&lt;@U999&gt;" in out
    assert "<!channel>" not in out
    assert "<!here>" not in out and "<@U888>" not in out
