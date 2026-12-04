import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import scheduler
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "scheduler_jobs.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "owner_user_id": "U_OWNER",
        "timezone": "UTC",
        "max_reminders": 100,
        "max_reminders_per_user": 50,
        "daily_digest_time": "09:00",
        "recap_channel_id": "C_RECAP",
        "recap_time": "21:00",
        "recap_reminder_minutes": 30,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_scheduler_small_helpers():
    assert scheduler._truthy("YES") is True
    assert scheduler._truthy("on") is True
    assert scheduler._truthy("0") is False
    assert scheduler._truthy(None) is False

    assert scheduler._valid_hhmm("00:00") is True
    assert scheduler._valid_hhmm("23:59") is True
    assert scheduler._valid_hhmm("24:00") is False
    assert scheduler._valid_hhmm("9") is False
    assert scheduler._valid_hhmm("") is False

    assert scheduler._shift_hhmm("00:15", -30) == "23:45"
    assert scheduler._shift_hhmm("23:45", 30) == "00:15"
    assert scheduler._shift_hhmm("bad", 30) == "00:00"

    assert scheduler._recurring_matches(
        {"recurrence": "daily:09:00", "target": "dm:U1"},
        recurrence="daily:09:00",
        target="dm:U1",
    )
    assert not scheduler._recurring_matches(
        {"recurrence": "daily:09:00", "target": "dm:U2"},
        recurrence="daily:09:00",
        target="dm:U1",
    )
    assert not scheduler._recurring_matches(None, recurrence=None, target="dm:U1")


def test_personal_updates_default_on_and_can_be_disabled(tmp_path):
    old = runtime.db
    try:
        runtime.db = None
        assert scheduler._personal_updates_on() is True
        db = _db(tmp_path)
        runtime.db = db
        assert scheduler._personal_updates_on() is True
        db.kv_set("config:personal_updates", "false")
        assert scheduler._personal_updates_on() is False
    finally:
        runtime.db = old


def test_optional_job_is_created_updated_and_cancelled(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        assert db.find_recurring("wrapup", "U_OWNER") is None

        db.kv_set("config:wrapup", "true")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        first = db.find_recurring("wrapup", "U_OWNER")
        assert first["recurrence"] == "daily:22:00"
        assert first["target"] == "dm:U_OWNER"

        # Re-running with the same schedule is idempotent.
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        assert db.active_reminder_count() == 1

        # Disabling cancels the existing job.
        db.kv_set("config:wrapup", "false")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        assert db.find_recurring("wrapup", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_optional_job_ignores_invalid_times_and_personal_off(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:wrapup", "true")
        db.kv_set("config:wrapup_time", "99:99")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        assert db.find_recurring("wrapup", "U_OWNER") is None

        db.kv_set("config:wrapup_time", "22:00")
        db.kv_set("config:personal_updates", "false")
        scheduler._ensure_optional_job(
            kind="wrapup",
            enabled_key="wrapup",
            time_key="wrapup_time",
            default_time="22:00",
            label="end-of-day wrap-up",
        )
        assert db.find_recurring("wrapup", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_weekly_job_uses_the_default_and_respects_disable(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        scheduler._ensure_weekly_job()
        assert db.find_recurring("weekly", "U_OWNER") is None

        db.kv_set("config:weekly", "true")
        scheduler._ensure_weekly_job()
        row = db.find_recurring("weekly", "U_OWNER")
        assert row["recurrence"] == "weekly:0:09:00"

        db.kv_set("config:weekly_time", "nonsense")
        db.cancel_reminders_by_kind("weekly")
        scheduler._ensure_weekly_job()
        assert db.find_recurring("weekly", "U_OWNER") is None

        db.kv_set("config:weekly_time", "fri 17:30")
        scheduler._ensure_weekly_job()
        assert db.find_recurring("weekly", "U_OWNER")["recurrence"] == "weekly:4:17:30"

        db.kv_set("config:weekly", "false")
        scheduler._ensure_weekly_job()
        assert db.find_recurring("weekly", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_digest_job_creation_and_cancellation(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        scheduler._ensure_digest_job()
        row = db.find_recurring("digest", "U_OWNER")
        assert row["recurrence"] == "daily:09:00"
        assert row["target"] == "dm:U_OWNER"

        db.kv_set("config:daily_digest", "false")
        scheduler._ensure_digest_job()
        assert db.find_recurring("digest", "U_OWNER") is None

        db.kv_del("config:daily_digest")
        runtime.settings = _settings(daily_digest_time="")
        scheduler._ensure_digest_job()
        assert db.find_recurring("digest", "U_OWNER") is None

        runtime.settings = _settings(daily_digest_time="bad")
        scheduler._ensure_digest_job()
        assert db.find_recurring("digest", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_recap_jobs_create_public_prompt_and_private_reminder(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        scheduler._ensure_recap_jobs()
        public = db.find_recurring("recap_public", "U_OWNER")
        reminder = db.find_recurring("recap_reminder", "U_OWNER")
        assert public["recurrence"] == "daily:21:00"
        assert public["target"] == "C_RECAP"
        assert reminder["recurrence"] == "daily:20:30"
        assert reminder["target"] == "dm:U_OWNER"
        assert "30 minutes" in reminder["text"]

        # Idempotent when nothing changed.
        scheduler._ensure_recap_jobs()
        assert db.active_reminder_count() == 2

        db.kv_set("config:recaps", "false")
        scheduler._ensure_recap_jobs()
        assert db.find_recurring("recap_public", "U_OWNER") is None
        assert db.find_recurring("recap_reminder", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_recap_jobs_skip_when_no_channel_or_reminders_are_off(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(recap_channel_id=None)
    try:
        scheduler._ensure_recap_jobs()
        assert db.active_reminder_count() == 0

        runtime.settings = _settings(recap_reminder_minutes=0)
        scheduler._ensure_recap_jobs()
        assert db.find_recurring("recap_public", "U_OWNER") is not None
        assert db.find_recurring("recap_reminder", "U_OWNER") is None
    finally:
        runtime.db, runtime.settings = old


def test_tick_advances_due_scheduled_tasks_and_reminders(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        task_id = db.add_scheduled_task(
            user_id="U_OWNER",
            channel_id="C1",
            thread_ts=None,
            prompt="status",
            next_run=(datetime.now(UTC) - timedelta(minutes=1)).timestamp(),
            recurrence="every:60",
        )
        reminder_id = db.add_reminder(
            user_id="U_OWNER",
            target="dm:U_OWNER",
            text="stretch",
            next_run=datetime.now(UTC) - timedelta(minutes=1),
            recurrence="every:10",
        )
        run_task = AsyncMock()
        deliver = AsyncMock(return_value=True)
        monkeypatch.setattr(scheduler.ai_tasks, "run_scheduled_task", run_task)
        monkeypatch.setattr(scheduler, "_deliver", deliver)

        async def run():
            await scheduler._tick()
            await asyncio.sleep(0)

        asyncio.run(run())
        run_task.assert_awaited_once()
        deliver.assert_awaited_once()
        task_row = db._one("SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,))
        assert task_row["next_run"] > time.time()
        reminder_row = db.reminder(reminder_id)
        assert reminder_row["next_run"] > time.time()
    finally:
        runtime.db, runtime.settings = old


def test_deliver_returns_false_without_a_client(monkeypatch):
    old = runtime.client
    runtime.client = None
    try:
        assert asyncio.run(scheduler._deliver({"target": "dm:U1", "text": "x"})) is False
    finally:
        runtime.client = old


def test_deliver_skips_disabled_recap_jobs(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    try:
        db.kv_set("config:recaps", "false")
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"kind": "recap_public", "target": "C_RECAP", "text": "x"}
                )
            )
            is True
        )
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"kind": "recap_reminder", "target": "dm:U1", "text": "x"}
                )
            )
            is True
        )
    finally:
        runtime.db, runtime.settings, runtime.client = old


def test_deliver_skips_disabled_optional_jobs_and_personal_updates(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    try:
        db.kv_set("config:personal_updates", "false")
        for kind in ("wrapup", "morning", "sky", "weekly", "digest"):
            assert (
                asyncio.run(
                    scheduler._deliver(
                        {"kind": kind, "target": "dm:U_OWNER", "text": "x"}
                    )
                )
                is True
            )

        db.kv_del("config:personal_updates")
        db.kv_set("config:wrapup", "false")
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"kind": "wrapup", "target": "dm:U_OWNER", "text": "x"}
                )
            )
            is True
        )
    finally:
        runtime.db, runtime.settings, runtime.client = old


def test_deliver_posts_built_optional_text_and_falls_back_to_the_bot(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client, runtime.user_client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    runtime.user_client = SimpleNamespace()
    try:
        db.kv_set("config:wrapup", "true")
        monkeypatch.setattr(
            scheduler.wrapup, "build_wrapup", AsyncMock(return_value="end of day")
        )
        post = AsyncMock(side_effect=[None, {"ok": True}])
        monkeypatch.setattr(scheduler, "post", post)
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"id": 1, "kind": "wrapup", "target": "dm:U_OWNER", "text": "x"}
                )
            )
            is True
        )
        assert post.await_count == 2
        assert post.await_args.args[1] == "U_OWNER"

        post.reset_mock()
        post.side_effect = [{"ok": True}]
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"id": 2, "kind": "reminder", "target": "C1", "text": "hello"}
                )
            )
            is True
        )
        assert post.await_args.args[1] == "C1"
        assert post.await_args.args[2] == "hello"
    finally:
        runtime.db, runtime.settings, runtime.client, runtime.user_client = old


def test_deliver_handles_empty_optional_text_and_build_errors(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    try:
        db.kv_set("config:sky", "true")
        monkeypatch.setattr(
            scheduler.sky, "build_sky", AsyncMock(return_value=None)
        )
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"kind": "sky", "target": "dm:U_OWNER", "text": "x"}
                )
            )
            is True
        )

        async def broken():
            raise RuntimeError("boom")

        monkeypatch.setattr(scheduler.sky, "build_sky", broken)
        assert (
            asyncio.run(
                scheduler._deliver(
                    {"kind": "sky", "target": "dm:U_OWNER", "text": "x"}
                )
            )
            is False
        )
    finally:
        runtime.db, runtime.settings, runtime.client = old


def test_start_and_stop_manage_the_background_task(monkeypatch):
    class FakeTask:
        def __init__(self):
            self.cancelled = False
            self.done_flag = False

        def done(self):
            return self.done_flag

        def cancel(self):
            self.cancelled = True
            self.done_flag = True

        def __await__(self):
            async def noop():
                return None

            return noop().__await__()

    fake = FakeTask()
    monkeypatch.setattr(scheduler, "_task", fake)
    monkeypatch.setattr(scheduler, "_scheduled_jobs", set())
    monkeypatch.setattr(scheduler.asyncio, "create_task", lambda *args, **kwargs: fake)
    assert scheduler.start() is fake
    asyncio.run(scheduler.stop())
    assert fake.cancelled is True
    assert scheduler._task is None
