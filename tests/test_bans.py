import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import bans
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "bans.db"))
    db.init()
    return db


def test_ban_db_expiry(tmp_path):
    db = _db(tmp_path)
    db.add_ban("U1", reason="spam", created_by="U_ADMIN", expires_at="2999-01-01T00:00:00+00:00")
    assert db.ban_for("U1") is not None
    assert db.bans()[0]["reason"] == "spam"
    db.add_ban("U2", reason="old", expires_at="2000-01-01T00:00:00+00:00")
    assert db.ban_for("U2") is None
    assert len(db.bans()) == 1
    assert db.remove_ban("U1") is True


def test_ban_command_and_unban(tmp_path):
    db = _db(tmp_path)
    settings = SimpleNamespace(
        owner_user_id="U_OWNER", is_admin=lambda user: user == "U_ADMIN"
    )
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        asyncio.run(
            bans.cmd_ban(
                AsyncMock(),
                {
                    "user_id": "U_ADMIN",
                    "channel_id": "C1",
                    "text": "<@U1> 7d spammy",
                },
                client,
            )
        )
        assert db.ban_for("U1")["reason"] == "spammy"
        client.reset_mock()
        asyncio.run(
            bans.cmd_unban(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "<@U1>"},
                client,
            )
        )
        assert db.ban_for("U1") is None
    finally:
        runtime.db, runtime.settings = old


def test_ban_blocks_commands(tmp_path):
    from bot.features.router import cmd_router

    async def main():
        db = _db(tmp_path)
        settings = SimpleNamespace(owner_user_id="U_OWNER", is_admin=lambda _u: False)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            db.add_ban("U1", reason="x", expires_at="2999-01-01T00:00:00+00:00")
            client = AsyncMock()
            await cmd_router(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "help"},
                client,
            )
            assert "banned" in client.chat_postEphemeral.await_args.kwargs["text"]
        finally:
            runtime.db, runtime.settings = old
            db.close()

    asyncio.run(main())
