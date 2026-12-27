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


def test_short_ban_across_the_autumn_clock_change_is_accepted(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from bot.ai import tools

    berlin = ZoneInfo("Europe/Berlin")
    before = datetime(2026, 10, 25, 2, 45, tzinfo=berlin)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return before

    later = datetime(2026, 10, 25, 2, 15, fold=1, tzinfo=berlin)
    monkeypatch.setattr(tools, "datetime", Clock)
    monkeypatch.setattr(tools, "tzinfo", lambda: berlin)
    monkeypatch.setattr(tools, "parse_when", lambda *a, **k: SimpleNamespace(when=later))
    db = Database(str(tmp_path / "bans.db"))
    db.init()
    box = tools.Toolbox.__new__(tools.Toolbox)

    async def find(_ctx, _query):
        return {"id": "U999"}

    box._find_user = find
    ctx = SimpleNamespace(
        db=db, user_id="U_OWNER", is_owner=True, is_admin=True,
        settings=SimpleNamespace(owner_user_id="U_OWNER", is_admin=lambda user: user == "U_OWNER"),
    )
    result = asyncio.run(box._tool_manage_bans({"action": "add", "user": "<@U999>", "duration": "30m"}, ctx))
    assert result.startswith("banned"), result
