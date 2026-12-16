import asyncio
import logging
import time
from types import SimpleNamespace

from bot.db import Database
from bot.features import retention
from bot.runtime import runtime


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        sandbox_dir=tmp_path / "sandboxes",
        browser_dir=tmp_path / "browser",
        log_dir=tmp_path / "logs",
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "bot.db",
        sandbox_max_workspaces=5,
        sandbox_exec_timeout=30,
        sandbox_max_exec_timeout=60,
        memory_retention_days=180,
        sandbox_ttl_days=7,
        storage_min_free_gb=1.0,
    )


def _db(tmp_path) -> Database:
    settings = _settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(str(settings.db_path))
    db.init()
    return db


def test_human_sizes_round_to_the_nearest_unit():
    assert retention._human(0) == "0.0B"
    assert retention._human(1023) == "1023.0B"
    assert retention._human(1024) == "1.0KB"
    assert retention._human(1024**3) == "1.0GB"
    assert retention._human(1024**4) == "1.0TB"
    assert retention._human(1024**5) == "1024.0TB"


def test_dir_size_counts_files_but_not_symlinks(tmp_path):
    root = tmp_path / "root"
    (root / "nested").mkdir(parents=True)
    (root / "a.txt").write_text("12345", encoding="utf-8")
    (root / "nested" / "b.txt").write_text("123", encoding="utf-8")
    (root / "link").symlink_to(root / "a.txt")

    assert retention._dir_size(root) == 8
    assert retention._dir_size(tmp_path / "missing") == 0


def test_config_helpers_fall_back_on_missing_and_invalid_values(tmp_path):
    db = _db(tmp_path)
    assert retention._cfg_int(None, "missing", 7) == 7
    assert retention._cfg_int(db, "missing", 7) == 7
    assert retention._cfg_float(db, "missing", 1.5) == 1.5

    db.kv_set("config:memory_retention_days", "30")
    db.kv_set("config:storage_min_free_gb", "2.5")
    assert retention._cfg_int(db, "memory_retention_days", 180) == 30
    assert retention._cfg_float(db, "storage_min_free_gb", 1.0) == 2.5

    db.kv_set("config:memory_retention_days", "not-a-number")
    db.kv_set("config:storage_min_free_gb", "")
    assert retention._cfg_int(db, "memory_retention_days", 180) == 180
    assert retention._cfg_float(db, "storage_min_free_gb", 1.0) == 1.0


def test_prune_now_reports_counts_and_removes_old_backups(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    db = _db(tmp_path)
    (settings.data_dir / "bot.db.bak.old").write_text("old", encoding="utf-8")
    old = time.time() - 8 * 86400
    (settings.data_dir / "bot.db.bak.old").touch()
    import os

    os.utime(settings.data_dir / "bot.db.bak.old", (old, old))
    (settings.data_dir / "bot.db.bak.new").write_text("new", encoding="utf-8")

    monkeypatch.setattr(
        "bot.features.dm_chats.prune_secret", lambda: None
    )
    result = retention.prune_now(db, settings)
    assert result["messages"] == 0
    assert result["vectors"] == 0
    assert result["sandboxes"] == 0
    assert result["backups"] == 1
    assert not (settings.data_dir / "bot.db.bak.old").exists()
    assert (settings.data_dir / "bot.db.bak.new").exists()


def test_storage_report_lists_the_important_paths(tmp_path):
    settings = _settings(tmp_path)
    db = _db(tmp_path)
    (settings.data_dir / "note.txt").write_text("hello", encoding="utf-8")

    report = retention.storage_report(settings, db)
    assert "*storage*" in report
    assert "bot.db" in report
    assert "sandboxes:" in report
    assert "retention: history 180d · sandboxes 7d" in report


def test_tick_prunes_once_per_day_and_warns_on_low_disk(
    tmp_path, monkeypatch, caplog
):
    settings = _settings(tmp_path)
    db = _db(tmp_path)
    monkeypatch.setattr(retention, "runtime_db", lambda: db)
    monkeypatch.setattr(retention, "runtime_settings", lambda: settings)
    monkeypatch.setattr(retention, "_last_day", "")
    prune_calls = []

    def prune(*_args):
        prune_calls.append(True)
        return {
            "messages": 1,
            "vectors": 0,
            "usage_rows": 0,
            "reminders": 0,
            "scheduled_tasks": 0,
            "pending_actions": 0,
            "anchor_proposals": 0,
            "sandboxes": 0,
            "backups": 0,
            "dm_chats": 0,
            "secret_markers": 0,
        }

    monkeypatch.setattr(retention, "prune_now", prune)
    monkeypatch.setattr(
        retention.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=10 * 1024**3),
    )

    with caplog.at_level(logging.INFO):
        asyncio.run(retention.tick())
    assert len(prune_calls) == 1
    assert "storage prune" in caplog.text
    assert retention._last_day

    # A second tick on the same day does nothing.
    asyncio.run(retention.tick())
    assert len(prune_calls) == 1

    monkeypatch.setattr(retention, "_last_day", "")
    monkeypatch.setattr(
        retention.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=0),
    )
    with caplog.at_level(logging.WARNING):
        asyncio.run(retention.tick())
    assert "low disk" in caplog.text


def test_tick_does_nothing_without_runtime_state(monkeypatch):
    monkeypatch.setattr(retention, "runtime_db", lambda: None)
    monkeypatch.setattr(retention, "runtime_settings", lambda: None)
    monkeypatch.setattr(retention, "_last_day", "")
    asyncio.run(retention.tick())
    assert retention._last_day == ""


def test_tick_keeps_the_day_marker_when_pruning_fails(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(retention, "runtime_db", lambda: _db(tmp_path))
    monkeypatch.setattr(retention, "runtime_settings", lambda: settings)
    monkeypatch.setattr(retention, "_last_day", "")
    monkeypatch.setattr(
        retention, "prune_now", lambda *_args: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    asyncio.run(retention.tick())
    assert retention._last_day == ""


def test_runtime_helpers_use_the_process_runtime(tmp_path):
    old_db, old_settings = runtime.db, runtime.settings
    try:
        runtime.db, runtime.settings = "db", "settings"
        assert retention.runtime_db() == "db"
        assert retention.runtime_settings() == "settings"
    finally:
        runtime.db, runtime.settings = old_db, old_settings


def test_prune_ephemeral_kv_drops_old_dated_keys(tmp_path):
    from datetime import datetime, timedelta, timezone

    db = _db(tmp_path)
    today = datetime.now(timezone.utc).date().isoformat()
    old_day = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
    db.kv_set(f"proactive:{old_day}", "3")
    db.kv_set(f"proactive:{today}", "1")
    db.kv_set(f"quota:hcai:{old_day}", "12.50")
    db.kv_set("report:last:U1", str(time.time() - 40 * 86400))
    db.kv_set("report:last:U2", str(time.time()))
    db.kv_set("report:last:U3", "not-a-timestamp")
    db.kv_set("config:bot_name", "nugget")  # fixed-name keys are never touched
    db.kv_set("cache:google_access_token", "x")  # cache keys are never touched

    removed = db.prune_ephemeral_kv(30)
    assert removed == 3
    assert db.kv_get(f"proactive:{old_day}") is None
    assert db.kv_get(f"quota:hcai:{old_day}") is None
    assert db.kv_get("report:last:U1") is None
    assert db.kv_get(f"proactive:{today}") == "1"
    assert db.kv_get("report:last:U2") is not None
    assert db.kv_get("report:last:U3") is not None  # unreadable value is kept
    assert db.kv_get("config:bot_name") == "nugget"
    assert db.kv_get("cache:google_access_token") == "x"
    # days<=0 disables pruning entirely
    assert db.prune_ephemeral_kv(0) == 0


def test_prune_aux_tables_clamps_stats_window(tmp_path):
    from datetime import datetime, timedelta, timezone

    db = _db(tmp_path)
    now = datetime.now(timezone.utc)
    ancient = (now - timedelta(days=70)).isoformat(timespec="seconds")
    old = (now - timedelta(days=10)).isoformat(timespec="seconds")
    recent = now.isoformat(timespec="seconds")
    ancient_day = (now - timedelta(days=70)).date().isoformat()
    old_day = (now - timedelta(days=10)).date().isoformat()
    recent_day = now.date().isoformat()

    def add_event(ts):
        db._write(
            "INSERT INTO member_events (user_id, kind, channel_id, created_at) VALUES ('U1', 'join', 'C1', ?)",
            (ts,),
        )

    for ts in (ancient, old, recent):
        add_event(ts)
    for ts, thread in ((ancient, "1.0"), (old, "2.0"), (recent, "3.0")):
        db._write(
            "INSERT INTO bot_threads (channel_id, thread_ts, created_at, owner) VALUES ('C1', ?, ?, 'bot')",
            (thread, ts),
        )
    for day, ts in ((ancient_day, ancient), (old_day, old), (recent_day, recent)):
        db._write(
            "INSERT INTO message_counts (user_id, day, count, checked_at) VALUES ('U1', ?, 5, ?)",
            (day, ts),
        )
    closed_poll = "p-old"
    db.create_poll(closed_poll, "C1", "old poll?", ["a", "b"], "U1")
    db._execute("UPDATE polls SET created_at = ? WHERE id = ?", (ancient, closed_poll))
    db.vote_poll(closed_poll, "U1", 0)
    db.close_poll(closed_poll)
    open_poll = "p-new"
    db.create_poll(open_poll, "C1", "new poll?", ["a", "b"], "U1")
    db._execute("UPDATE polls SET created_at = ? WHERE id = ?", (recent, open_poll))

    # retention of 5 days: the stats tables clamp to a 30-day window, so only
    # the 70-day-old rows go there, while bot_threads and closed polls use the
    # 5-day cutoff
    result = db.prune_aux_tables(5)
    assert result == {
        "member_events": 1,
        "message_counts": 1,
        "bot_threads": 2,
        "closed_polls": 1,
        "emoji_uploads": 0,
        "notes": 0,
        "spawn_widgets": 0,
    }
    assert db.poll(closed_poll) is None
    assert db.poll(open_poll) is not None
    assert db.poll_counts(closed_poll) == ([], 0)

    # days<=0 disables pruning entirely
    assert db.prune_aux_tables(0) == {
        "member_events": 0,
        "message_counts": 0,
        "bot_threads": 0,
        "closed_polls": 0,
        "emoji_uploads": 0,
        "notes": 0,
        "spawn_widgets": 0,
    }


def test_prune_history_also_prunes_old_recap_entries(tmp_path):
    from datetime import datetime, timedelta, timezone

    from bot.db import iso, utcnow

    db = _db(tmp_path)
    old = iso(utcnow() - timedelta(days=400))
    db.add_recap_entry(user_id="U1", day="2020-01-01", text="old entry", kind="public", channel_id="C1", message_ts="1.0")
    db._execute("UPDATE recap_entries SET created_at = ?", (old,))
    db.add_recap_entry(user_id="U1", day=datetime.now(timezone.utc).date().isoformat(), text="new entry", channel_id="C1", message_ts="2.0")

    counts = db.prune_history(180)
    assert counts["recap_entries"] == 1
    assert counts["messages"] == 0
    remaining = db.recap_entries("U1")
    assert len(remaining) == 1 and remaining[0]["text"] == "new entry"
    # disabled when days<=0
    assert db.prune_history(0)["recap_entries"] == 0


def test_prune_history_also_prunes_old_feedback(tmp_path):
    from datetime import timedelta

    from bot.db import iso, utcnow

    db = _db(tmp_path)
    old = iso(utcnow() - timedelta(days=400))
    db.add_feedback(message_ts="1.0", channel_id="C1", user_id="U1", rating=1)
    db._execute("UPDATE feedback SET created_at = ?", (old,))
    db.add_feedback(message_ts="2.0", channel_id="C1", user_id="U1", rating=5)

    counts = db.prune_history(180)
    assert counts["feedback"] == 1
    assert db.feedback_count() == 1
    assert db.prune_history(0)["feedback"] == 0


def test_prune_aux_tables_prunes_old_spawn_widgets(tmp_path):
    from datetime import timedelta

    from bot.db import iso, utcnow

    db = _db(tmp_path)
    old = iso(utcnow() - timedelta(days=70))
    db.create_signup("old-signup", "C1", "Old", "", 1, "U1", waitlist=True)
    db.join_signup("old-signup", "U2")
    db.join_signup("old-signup", "U3")
    db.create_checkin("old-checkin", "C1", "Old", "", "U1")
    db.toggle_checkin("old-checkin", "U2")
    db.create_info_button("old-info", "text", "", "U1")
    db.create_reminder_button("old-remind", "in 1h", "text", "U1")
    db.create_shift_board(
        "old-shift", "C1", "Old shift", "", [{"label": "Setup", "capacity": 1}], "U1"
    )
    db.claim_shift("old-shift", 0, "U2")
    db.create_raffle("old-raffle", "C1", "Old raffle", "", "U1")
    db.toggle_raffle_entry("old-raffle", "U2")
    db.create_form(
        "old-form",
        "C1",
        "C1",
        "Old form",
        "",
        "",
        "open",
        [{"label": "Q", "type": "short", "required": True, "placeholder": ""}],
        False,
        "U1",
    )
    db.add_form_submission(
        "old-form", "U2", [{"label": "Q", "value": "a"}], "h", delivered=True
    )
    db.create_counter("old-counter", "C1", "Old counter", "", None, "U1")
    db.create_claim_button("old-claim", "C1", "Old claim", "", "U1")
    db.create_signup("fresh", "C1", "New", "", None, "U1")
    db.create_signup(
        "scheduled-signup",
        "C1",
        "Scheduled",
        "",
        1,
        "U1",
        waitlist=True,
        closes_at=(utcnow() + timedelta(days=30)).timestamp(),
    )
    db._execute(
        "INSERT INTO spawn_signup_members (signup_id, user_id, created_at) "
        "VALUES ('scheduled-signup', 'U2', ?)",
        (old,),
    )
    db._execute(
        "INSERT INTO spawn_signup_waitlist (signup_id, user_id, created_at) "
        "VALUES ('scheduled-signup', 'U3', ?)",
        (old,),
    )
    db.create_form(
        "fresh-form",
        "C1",
        "C1",
        "Fresh form",
        "",
        "",
        "open",
        [{"label": "Q", "type": "short", "required": True, "placeholder": ""}],
        False,
        "U1",
    )
    old_submission = db.add_form_submission(
        "fresh-form", "U2", [{"label": "Q", "value": "old"}], "h", delivered=True
    )
    db._execute(
        "UPDATE spawn_form_submissions SET created_at = ? WHERE id = ?",
        (old, old_submission),
    )
    db._execute(
        "UPDATE spawn_signups SET created_at = ? WHERE id = 'scheduled-signup'",
        (old,),
    )
    for table in (
        "spawn_signups",
        "spawn_checkins",
        "spawn_info_buttons",
        "spawn_reminder_buttons",
        "spawn_shift_boards",
        "spawn_raffles",
        "spawn_forms",
        "spawn_counters",
        "spawn_claim_buttons",
    ):
        db._execute(
            f"UPDATE {table} SET created_at = ? WHERE id LIKE 'old-%'", (old,)
        )
    result = db.prune_aux_tables(5)
    assert result["spawn_widgets"] == 9
    assert db.signup("old-signup") is None
    assert db.signup_members("old-signup") == []
    assert db.signup_waitlist("old-signup") == []
    assert db.checkin("old-checkin") is None
    assert db.checkin_members("old-checkin") == []
    assert db.info_button("old-info") is None
    assert db.reminder_button("old-remind") is None
    assert db.shift_board("old-shift") is None
    assert db.shift_claims("old-shift") == []
    assert db.raffle("old-raffle") is None
    assert db.raffle_entries("old-raffle") == []
    assert db.form("old-form") is None
    assert db.form_submissions("old-form") == []
    assert db.counter("old-counter") is None
    assert db.claim_button("old-claim") is None
    assert db.signup("fresh") is not None
    assert db.signup("scheduled-signup") is not None
    assert db.signup_members("scheduled-signup") == ["U2"]
    assert db.signup_waitlist("scheduled-signup") == ["U3"]
    assert db.form("fresh-form") is not None
    assert db.form_submissions("fresh-form") == []


def test_prune_aux_tables_prunes_old_notes(tmp_path):
    from datetime import timedelta

    from bot.db import iso, utcnow

    db = _db(tmp_path)
    old = iso(utcnow() - timedelta(days=70))
    nid = db.add_note("U1", "old note")
    db._execute("UPDATE notes SET created_at = ? WHERE id = ?", (old, nid))
    db.add_note("U1", "fresh note")

    result = db.prune_aux_tables(5)
    assert result["notes"] == 1
    assert [n["text"] for n in db.user_notes("U1", limit=1000)] == ["fresh note"]
    assert db.prune_aux_tables(0)["notes"] == 0


def test_add_note_caps_stored_notes_per_user(tmp_path):
    db = _db(tmp_path)
    for i in range(205):
        db.add_note("U1", f"note {i}")
    db.add_note("U2", "other user note")

    u1 = db.user_notes("U1", limit=1000)
    assert len(u1) == 200
    # oldest dropped: the five first notes are gone, the newest survive
    texts = {n["text"] for n in u1}
    assert "note 0" not in texts and "note 4" not in texts
    assert "note 5" in texts and "note 204" in texts
    # the cap is per user
    assert [n["text"] for n in db.user_notes("U2")] == ["other user note"]


def test_prune_keeps_undelivered_form_and_queued_signup_refresh(tmp_path):
    from datetime import timedelta

    from bot.db import iso, utcnow

    db = _db(tmp_path)
    old = iso(utcnow() - timedelta(days=70))
    db.create_form(
        "form-pending",
        "C1",
        "C1",
        "Pending form",
        "",
        "",
        "open",
        [{"label": "Q", "type": "short", "required": True, "placeholder": ""}],
        False,
        "U1",
    )
    db.add_form_submission("form-pending", "U2", [{"label": "Q", "value": "a"}], "s")
    db._execute("UPDATE spawn_forms SET created_at = ? WHERE id = 'form-pending'", (old,))
    db.create_signup("signup-due", "C1", "Due", "", None, "U1")
    db.close_signup("signup-due")
    db.queue_refresh("signup", "signup-due")
    db._execute("UPDATE spawn_signups SET created_at = ? WHERE id = 'signup-due'", (old,))
    db.prune_aux_tables(5)
    assert db.form("form-pending") is not None
    assert len(db.form_submissions("form-pending")) == 1
    assert db.signup("signup-due") is not None
