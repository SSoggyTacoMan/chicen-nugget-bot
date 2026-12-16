from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.ai.tools import ToolContext, Toolbox
from bot.db import Database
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

        asyncio.run(run())
    finally:
        db.close()
