import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from bot.db import Database
from bot.features.commands import cmd_config
from bot.runtime import runtime


def test_config_sets_guard_modes_and_blocklists(tmp_path):
    db = Database(str(tmp_path / "cfg.db"))
    db.init()
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = MagicMock()
    runtime.settings.owner_user_id = "U_ADMIN"
    runtime.settings.is_admin.side_effect = lambda uid: uid == "U_ADMIN"
    runtime.settings.ai_gate_enabled = True
    runtime.settings.ai_ambient_channels = frozenset()
    runtime.settings.ai_allowed.side_effect = lambda channel: True
    said = []

    async def say(client, command, text, ephemeral=True):
        said.append(text)

    async def run(text):
        with patch("bot.features.commands._say", new=say):
            await cmd_config(AsyncMock(), {"user_id": "U_ADMIN", "text": text, "channel_id": "C1"}, AsyncMock())
        return said[-1]

    try:
        assert "every channel" in asyncio.run(run("usergroup_guard on"))
        assert db.kv_get("config:usergroup_guard") == "true"
        reply = asyncio.run(run("usergroup_guard_blocked <#C12345678|general>, C87654321"))
        assert db.kv_get("config:usergroup_guard_blocked") == "C12345678,C87654321"
        assert "except" in reply
        assert "ambient channels" in asyncio.run(run("thread_helper follow"))
        assert db.kv_get("config:thread_helper") == "follow"
        assert "off" in asyncio.run(run("ping_guard off"))
        assert db.kv_get("config:usergroup_guard") == "false"
        assert "is `follow`" in asyncio.run(run("thread_helper sometimes"))
        all_channels = AsyncMock(return_value=[{"id": "C99999999", "name": "random"}])
        with patch("bot.features.commands.all_channels", new=all_channels):
            reply = asyncio.run(run("usergroup_guard_blocked #random, #misspeled"))
        assert "unchanged" in reply and "misspeled" in reply
        assert db.kv_get("config:usergroup_guard_blocked") == "C12345678,C87654321"
        asyncio.run(run("usergroup_guard_blocked clear"))
        assert db.kv_get("config:usergroup_guard_blocked") == ""
    finally:
        runtime.db, runtime.settings = old_db, old_settings
