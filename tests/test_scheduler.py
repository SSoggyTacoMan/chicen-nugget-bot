from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from bot.db import Database
from bot.features import scheduler
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "scheduler.db"))
    db.init()
    return db


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        owner_user_id="U_OWNER",
        max_reminders=100,
        max_reminders_per_user=50,
    )


def test_optional_job_moves_when_the_configured_time_changes(tmp_path):
    db = _db(tmp_path)
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = _settings()
    try:
        db.kv_set("config:wrapup", "true")
        db.kv_set("config:wrapup_time", "22:00")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        first = db.find_recurring("wrapup", "U_OWNER")
        assert first is not None
        assert first["recurrence"] == "daily:22:00"

        db.kv_set("config:wrapup_time", "23:30")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        second = db.find_recurring("wrapup", "U_OWNER")
        assert second is not None
        assert second["recurrence"] == "daily:23:30"
        # The old row is cancelled, not left to fire at the old time.
        assert db.active_reminder_count() == 1
    finally:
        runtime.db = old_db
        runtime.settings = old_settings


def test_failed_one_shot_reminder_is_recorded_not_called_delivered(tmp_path):
    db = _db(tmp_path)
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = _settings()
    try:
        reminder_id = db.add_reminder(
            user_id="U_OWNER",
            target="dm:U_OWNER",
            text="take a break",
            next_run=datetime.now(timezone.utc) - timedelta(minutes=1),
            recurrence=None,
        )

        async def fail(_reminder):
            return False

        with patch.object(scheduler, "_deliver", fail):
            asyncio.run(scheduler._tick())

        row = db.reminder(reminder_id)
        assert row is not None
        assert row["done"] == 1
        assert "did not deliver" in (row["error"] or "")
    finally:
        runtime.db = old_db
        runtime.settings = old_settings


def test_reminder_delivery_disarms_broadcasts(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot.db import Database
    from bot.features import scheduler
    from bot.runtime import runtime

    db = Database(str(tmp_path / "sched.db"))
    db.init()
    old = (runtime.db, runtime.settings, runtime.client)
    runtime.db, runtime.settings = db, SimpleNamespace(
        owner_user_id="U_OWNER", ai_enabled=False, recap_time="", personal_updates=False,
    )
    runtime.client = AsyncMock()
    posted = []

    async def fake_post(client, channel, text, **kw):
        posted.append((channel, text))
        return {"ok": True, "ts": "1.0"}

    try:
        monkeypatch.setattr(scheduler, "post", fake_post)
        rid = db.add_reminder(
            "U_OWNER", "C1", "standup <!channel> <@U999>", datetime(2030, 1, 1, tzinfo=timezone.utc), None
        )
        reminder = db.reminder(rid)
        assert asyncio.run(scheduler._deliver(reminder))
        channel, text = posted[-1]
        assert channel == "C1"
        assert "<!channel>" not in text
        assert "@channel" in text
    finally:
        runtime.db, runtime.settings, runtime.client = old
