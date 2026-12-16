from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.ai.tools import ToolContext, Toolbox
from bot.db import Database
from bot.features import approvals
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "workspace.db"))
    db.init()
    return db


def _ctx(db, **overrides):
    client = AsyncMock()
    client.token = "xoxb-test"
    values = dict(
        db=db,
        settings=SimpleNamespace(
            owner_user_id="U_OWNER",
            ai_allow_admins=False,
            admin_private_access=False,
        ),
        client=client,
        user_client=None,
        bot_client=client,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="C_HERE",
        thread_ts=None,
        is_dm=False,
        is_owner=True,
        is_admin=False,
        approval_token="test",
    )
    values.update(overrides)
    return ToolContext(**values)


def test_manage_channel_rename_archive_unarchive(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            renamed = await box.execute(
                "manage_channel",
                {"action": "rename", "channel": "C_HERE", "name": "New Name!"},
                ctx,
            )
            assert "renamed <#C_HERE> to #new-name" in renamed
            ctx.client.conversations_rename.assert_awaited_once_with(
                channel="C_HERE", name="new-name"
            )
            archived = await box.execute(
                "manage_channel",
                {"action": "archive", "channel": "C_HERE"},
                ctx,
            )
            assert "archived <#C_HERE>" in archived
            ctx.client.conversations_archive.assert_awaited_once_with(channel="C_HERE")
            unarchived = await box.execute(
                "manage_channel",
                {"action": "unarchive", "channel": "C_HERE"},
                ctx,
            )
            assert "unarchived <#C_HERE>" in unarchived
            ctx.client.conversations_unarchive.assert_awaited_once_with(
                channel="C_HERE"
            )
            missing = await box.execute(
                "manage_channel",
                {"action": "rename", "channel": "C_HERE", "name": "!!!"},
                ctx,
            )
            assert "name is required" in missing

        asyncio.run(run())
        assert (
            approvals.approval_reason(
                "manage_channel", {"action": "archive", "channel": "C1"}
            )
            == "channel archive"
        )
        assert (
            approvals.approval_reason(
                "manage_channel", {"action": "rename", "channel": "C1"}
            )
            == "channel rename"
        )
    finally:
        db.close()


def test_manage_bans_add_list_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    target = "U012345678"
    try:
        async def run():
            with patch(
                "bot.ai.tools.user_info",
                AsyncMock(return_value={"id": target, "name": "trouble"}),
            ):
                banned = await box.execute(
                    "manage_bans",
                    {"action": "add", "user": target, "reason": "spam"},
                    ctx,
                )
                assert f"banned <@{target}>" in banned
            row = db.ban_for(target)
            assert row and row["reason"] == "spam"
            listed = json.loads(
                await box.execute("manage_bans", {"action": "list"}, ctx)
            )
            assert listed[0]["user_id"] == target
            with patch(
                "bot.ai.tools.user_info",
                AsyncMock(return_value={"id": target, "name": "trouble"}),
            ):
                removed = await box.execute(
                    "manage_bans",
                    {"action": "remove", "user": target},
                    ctx,
                )
            assert f"unbanned <@{target}>" in removed
            assert db.ban_for(target) is None

            owner_id = "U0OWNER01"
            ctx.settings.owner_user_id = owner_id
            with patch(
                "bot.ai.tools.user_info",
                AsyncMock(return_value={"id": owner_id}),
            ):
                refused = await box.execute(
                    "manage_bans",
                    {"action": "add", "user": owner_id},
                    ctx,
                )
            assert "won't ban the owner" in refused

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_manage_scheduled_messages_schedule_list_cancel(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    ctx.client.chat_scheduleMessage.return_value = SimpleNamespace(
        data={"scheduled_message_id": "Q123"}
    )
    ctx.client.scheduledMessages_list.return_value = SimpleNamespace(
        data={
            "scheduled_messages": [
                {
                    "id": "Q123",
                    "channel_id": "C_HERE",
                    "post_at": 123,
                    "text": "hello",
                }
            ]
        }
    )
    try:
        async def run():
            scheduled = await box.execute(
                "manage_scheduled_messages",
                {
                    "action": "schedule",
                    "when": "in 2h",
                    "text": "hello <!channel>",
                    "channel": "C_HERE",
                },
                ctx,
            )
            assert "scheduled message 'Q123'" in scheduled
            kwargs = ctx.client.chat_scheduleMessage.call_args.kwargs
            assert kwargs["channel"] == "C_HERE"
            assert "@channel" in kwargs["text"]
            assert kwargs["post_at"] > int(__import__("time").time())

            listed = json.loads(
                await box.execute("manage_scheduled_messages", {"action": "list"}, ctx)
            )
            assert listed == [
                {
                    "id": "Q123",
                    "channel_id": "C_HERE",
                    "thread_ts": "",
                    "post_at": 123,
                    "text": "hello",
                }
            ]
            cancelled = await box.execute(
                "manage_scheduled_messages",
                {"action": "cancel", "scheduled_id": "Q123"},
                ctx,
            )
            assert "cancelled scheduled message 'Q123'" in cancelled
            ctx.client.chat_deleteScheduledMessage.assert_awaited_once_with(
                channel="C_HERE", scheduled_message_id="Q123"
            )
            past = await box.execute(
                "manage_scheduled_messages",
                {"action": "schedule", "when": "2020-01-01 09:00", "text": "x"},
                ctx,
            )
            assert "past" in past
            far = await box.execute(
                "manage_scheduled_messages",
                {"action": "schedule", "when": "in 200d", "text": "x"},
                ctx,
            )
            assert "120 days" in far

        asyncio.run(run())
    finally:
        db.close()


def test_manage_scheduled_tasks_list_pause_resume_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            await box.execute(
                "schedule_task",
                {"when": "in 2h", "prompt": "daily check", "channel": "C_HERE"},
                ctx,
            )
            listed = json.loads(
                await box.execute("manage_scheduled_tasks", {"action": "list"}, ctx)
            )
            assert len(listed) == 1 and listed[0]["prompt"] == "daily check"
            task_id = listed[0]["id"]
            paused = await box.execute(
                "manage_scheduled_tasks",
                {"action": "pause", "task_id": task_id},
                ctx,
            )
            assert f"`#{task_id}` is paused" in paused
            assert db.scheduled_task(task_id)["enabled"] == 0
            resumed = await box.execute(
                "manage_scheduled_tasks",
                {"action": "resume", "task_id": task_id},
                ctx,
            )
            assert f"`#{task_id}` is resumed" in resumed
            removed = await box.execute(
                "manage_scheduled_tasks",
                {"action": "remove", "task_id": task_id},
                ctx,
            )
            assert f"removed scheduled task `#{task_id}`" in removed
            missing = await box.execute(
                "manage_scheduled_tasks",
                {"action": "pause", "task_id": task_id},
                ctx,
            )
            assert "no scheduled task" in missing

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_manage_anchors_list_propose_and_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db, old_client, old_settings = runtime.db, runtime.client, runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        is_admin=lambda user: user == "U_ADMIN",
        access_channel_id="C_ADMIN",
        admin_channel_id="C_ADMIN",
        logs_channel_id="",
    )
    try:
        async def run():
            empty = json.loads(
                await box.execute("manage_anchors", {"action": "list"}, ctx)
            )
            assert empty == []
            ctx.client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "4.2"})
            proposed = await box.execute(
                "manage_anchors",
                {
                    "action": "propose",
                    "channel": "C_HERE",
                    "text": "read the rules first",
                },
                ctx,
            )
            assert "proposal #1 created" in proposed
            assert db.anchor_proposal(1)["status"] == "pending"
            pending_list = json.loads(
                await box.execute("manage_anchors", {"action": "proposals"}, ctx)
            )
            assert pending_list[0]["id"] == 1
            assert pending_list[0]["approvals"] == 1
            approved = await box.execute(
                "manage_anchors",
                {
                    "action": "approve",
                    "proposal_id": 1,
                    "channel": "C_HERE",
                },
                ctx,
            )
            assert "already approved" in approved
            # approval by a second admin applies it
            ctx2 = _ctx(db, user_id="U_ADMIN", is_owner=False, is_admin=True)
            ctx2.client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "4.3"})
            applied = await box.execute(
                "manage_anchors",
                {"action": "approve", "proposal_id": 1, "channel": "C_HERE"},
                ctx2,
            )
            assert "anchor updated in <#C_HERE>" in applied
            anchor = db.anchor("C_HERE")
            assert anchor and anchor["text"] == "read the rules first"
            removed = await box.execute(
                "manage_anchors", {"action": "remove", "channel": "C_HERE"}, ctx
            )
            assert "anchor removed from <#C_HERE>" in removed
            assert db.anchor("C_HERE") is None

        asyncio.run(run())
    finally:
        runtime.db, runtime.client, runtime.settings = old_db, old_client, old_settings
        db.close()


def test_manage_help_channels_list_add_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            added = await box.execute(
                "manage_help_channels",
                {"action": "add", "channel": "C_HERE", "mode": "suggest"},
                ctx,
            )
            assert "help first-pass enabled in <#C_HERE>" in added
            listed = json.loads(
                await box.execute("manage_help_channels", {"action": "list"}, ctx)
            )
            assert listed == [
                {"channel_id": "C_HERE", "mode": "suggest", "created_by": "U_OWNER"}
            ]
            bad = await box.execute(
                "manage_help_channels",
                {"action": "add", "channel": "C_HERE", "mode": "nope"},
                ctx,
            )
            assert "mode must be ask or suggest" in bad
            removed = await box.execute(
                "manage_help_channels", {"action": "remove", "channel": "C_HERE"}, ctx
            )
            assert "removed <#C_HERE> from help channels" in removed
            again = await box.execute(
                "manage_help_channels", {"action": "remove", "channel": "C_HERE"}, ctx
            )
            assert "was not configured" in again

        asyncio.run(run())
    finally:
        db.close()


def test_manage_faq_add_list_update_remove_clear(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            added = await box.execute(
                "manage_faq",
                {"action": "add", "question": "How do I join?", "answer": "Use the button."},
                ctx,
            )
            assert "added FAQ entry `#1`" in added
            listed = json.loads(
                await box.execute("manage_faq", {"action": "list"}, ctx)
            )
            assert listed[0]["question"] == "How do I join?"

            found = json.loads(
                await box.execute(
                    "manage_faq", {"action": "search", "query": "button"}, ctx
                )
            )
            assert len(found) == 1

            updated = await box.execute(
                "manage_faq",
                {"action": "update", "entry_id": 1, "answer": "Press the join button."},
                ctx,
            )
            assert "updated FAQ entry `#1`" in updated
            assert db.search_faq("join", 1)[0]["answer"] == "Press the join button."

            removed = await box.execute(
                "manage_faq", {"action": "remove", "entry_id": 1}, ctx
            )
            assert "removed FAQ entry `#1`" in removed
            missing = await box.execute(
                "manage_faq", {"action": "update", "entry_id": 1, "answer": "x"}, ctx
            )
            assert "no FAQ entry" in missing
            await box.execute(
                "manage_faq",
                {"action": "add", "question": "q", "answer": "a"},
                ctx,
            )
            cleared = await box.execute("manage_faq", {"action": "clear"}, ctx)
            assert "removed 1 FAQ entries" in cleared

            with patch(
                "bot.slack_canvas.read_canvas",
                AsyncMock(return_value={"html": "<p>c</p>"}),
            ), patch(
                "bot.slack_canvas.parse_faq_html",
                return_value=[
                    {"question": "Canvas q", "answer": "Canvas a", "section_id": "s1"}
                ],
            ):
                imported = await box.execute(
                    "manage_faq",
                    {"action": "import_canvas", "canvas_id": "F123"},
                    ctx,
                )
            assert "imported 1 FAQ entries from `F123`" in imported
            assert db.list_faq()[0]["question"] == "Canvas q"

        asyncio.run(run())
    finally:
        db.close()
