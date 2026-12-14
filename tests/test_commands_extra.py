import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import commands
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "commands.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "owner_user_id": "U_OWNER",
        "is_admin": lambda user: user in {"U_ADMIN", "U_OWNER"},
        "ai_daily_budget_usd": 5.0,
        "ai_user_daily_budget_usd": 1.0,
        "ai_rate_limit_per_minute": 10,
        "ai_global_rate_limit_per_minute": 50,
        "ai_max_context_chars": 100_000,
        "ai_model": "main-model",
        "ai_fallback_model": "fallback-model",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_cmd_stats_is_admin_only_and_formats_workspace_stats(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.record_join("U1", "alice", "C1")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)

        asyncio.run(
            commands.cmd_stats(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only admins" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_stats(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "workspace stats" in ephemeral.await_args.args[3]
        assert "members tracked: *1*" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_budget_explains_when_ai_is_off(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings, runtime.budget)
    runtime.db, runtime.settings, runtime.budget = _db(tmp_path), _settings(), None
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)
        asyncio.run(
            commands.cmd_budget(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "ai is off" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings, runtime.budget = old


def test_cmd_budget_renders_usage_limits_and_breakdowns(tmp_path, monkeypatch):
    db = MagicMockDb()
    db.ai_usage.return_value = [
        {"kind": "chat", "model": "main", "calls": 2, "cost_usd": 0.12}
    ]
    db.ai_usage_by_user.return_value = [
        {"user_id": "U1", "calls": 2, "cost_usd": 0.12}
    ]
    status = SimpleNamespace(spent=1.2345, calls=7, day="2026-12-04")
    mine = SimpleNamespace(spent=0.5, calls=2, limit=1.0)
    budget = SimpleNamespace(
        status=lambda: status,
        user_status=lambda _user: mine,
    )
    old = (runtime.db, runtime.settings, runtime.budget)
    runtime.db, runtime.settings, runtime.budget = db, _settings(), budget
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(commands, "fallback_provider", lambda *_args: None)
        monkeypatch.setattr(commands, "quota_description", lambda _db: "")
        asyncio.run(
            commands.cmd_budget(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        text = ephemeral.await_args.args[3]
        assert "ai usage - today (UTC)" in text
        assert "you: *$0.5000*" in text
        assert "workspace: *$1.2345*" in text
        assert "per user: *$1.00/day*" in text
        assert "fallback ai: not configured" in text
        assert "your breakdown" in text
        assert "top users" in text
    finally:
        runtime.db, runtime.settings, runtime.budget = old


class MagicMockDb:
    def __init__(self):
        self.ai_usage = MagicMock()
        self.ai_usage_by_user = MagicMock()


def test_cmd_imageaccess_lists_and_changes_runtime_access(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(
        image_user_ids=frozenset({"U_ENV"})
    )
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "list"},
                SimpleNamespace(),
            )
        )
        assert "only admins" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "list"},
                SimpleNamespace(),
            )
        )
        assert "<@U_ENV>" in ephemeral.await_args.args[3]
        assert "_none_" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "add <@U2ABCDEFG>"},
                SimpleNamespace(),
            )
        )
        assert db.kv_get("config:image_users") == "U2ABCDEFG"
        assert "can generate" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "remove U2ABCDEFG"},
                SimpleNamespace(),
            )
        )
        assert db.kv_get("config:image_users") == ""
        assert "removed image access" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "add"},
                SimpleNamespace(),
            )
        )
        assert "usage" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_imageaccess(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "add not-a-user"},
                SimpleNamespace(),
            )
        )
        assert "Slack @mention" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_storage_reports_and_prunes(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(
            commands.retention,
            "storage_report",
            lambda *_args: "*storage*\n• data: 1.0MB",
        )
        monkeypatch.setattr(
            commands.retention,
            "prune_now",
            lambda *_args: {
                "messages": 1,
                "vectors": 2,
                "sandboxes": 3,
                "backups": 4,
                "dm_chats": 5,
                "secret_markers": 6,
                "reminders": 7,
                "scheduled_tasks": 8,
                "pending_actions": 9,
                "anchor_proposals": 10,
                "kv_keys": 11,
                "expired_bans": 12,
                "feedback": 13,
                "notes": 14,
                "member_events": 15,
                "message_counts": 16,
                "bot_threads": 17,
                "closed_polls": 18,
                "emoji_uploads": 19,
                "usage_rows": 20,
                "access_requests": 21,
                "ping_police": 22,
            },
        )

        asyncio.run(
            commands.cmd_storage(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "storage is admin only" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_storage(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "• data: 1.0MB" in ephemeral.await_args.args[3]
        assert "storage prune" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_storage(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "prune"},
                SimpleNamespace(),
            )
        )
        assert "pruned: 1 messages" in ephemeral.await_args.args[3]
        assert "workflow rows: 7 reminders" in ephemeral.await_args.args[3]
        assert "13 feedback, 14 notes" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_storage_handles_a_missing_database(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = None, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)
        asyncio.run(
            commands.cmd_storage(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "database is not available" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_reminders_and_cancel_cover_the_common_branches(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(commands, "post_ephemeral", ephemeral)

        asyncio.run(
            commands.cmd_reminders(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "no active reminders" in ephemeral.await_args.args[3]

        reminder_id = db.add_reminder(
            user_id="U1",
            target="dm:U1",
            text="stretch",
            next_run=datetime.now(UTC) + timedelta(hours=1),
            recurrence=None,
        )
        asyncio.run(
            commands.cmd_reminders(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "active reminders" in ephemeral.await_args.args[3]
        assert "stretch" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_cancel(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "abc"},
                SimpleNamespace(),
            )
        )
        assert "usage" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_cancel(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "999"},
                SimpleNamespace(),
            )
        )
        assert "no reminder" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_cancel(
                AsyncMock(),
                {"user_id": "U2", "channel_id": "C1", "text": str(reminder_id)},
                SimpleNamespace(),
            )
        )
        assert "belongs to someone else" in ephemeral.await_args.args[3]

        asyncio.run(
            commands.cmd_cancel(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": f"#{reminder_id}"},
                SimpleNamespace(),
            )
        )
        assert "cancelled reminder" in ephemeral.await_args.args[3]
        assert db.reminder(reminder_id)["done"] == 1

        asyncio.run(
            commands.cmd_cancel(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": str(reminder_id)},
                SimpleNamespace(),
            )
        )
        assert "already done" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_roll_and_choose(monkeypatch):
    post = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(commands, "post", post)
    monkeypatch.setattr(commands, "post_ephemeral", ephemeral)

    asyncio.run(
        commands.cmd_roll(
            AsyncMock(),
            {"user_id": "U1", "channel_id": "C1", "text": "not-dice"},
            SimpleNamespace(),
        )
    )
    assert "invalid dice notation" in ephemeral.await_args.args[3]

    asyncio.run(
        commands.cmd_roll(
            AsyncMock(),
            {"user_id": "U1", "channel_id": "C1", "text": "d20"},
            SimpleNamespace(),
        )
    )
    assert "rolled *d20*" in post.await_args.args[2]

    asyncio.run(
        commands.cmd_choose(
            AsyncMock(),
            {"user_id": "U1", "channel_id": "C1", "text": "one"},
            SimpleNamespace(),
        )
    )
    assert "usage" in ephemeral.await_args.args[3]

    monkeypatch.setattr(commands.random, "choice", lambda options: options[0])
    asyncio.run(
        commands.cmd_choose(
            AsyncMock(),
            {"user_id": "U1", "channel_id": "C1", "text": "pizza | tacos"},
            SimpleNamespace(),
        )
    )
    assert "I pick: *pizza*" in post.await_args.args[2]
