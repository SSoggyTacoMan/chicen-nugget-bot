import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import message_stats
from bot.db import Database
from bot.features import weekly
from bot.runtime import runtime


def _recent_day() -> str:
    # relative to today so the entry always falls inside build_weekly's 7-day window
    return message_stats.today().isoformat()


def _db(tmp_path):
    db = Database(str(tmp_path / "weekly.db"))
    db.init()
    return db


def test_weekly_uses_recap_entries(tmp_path):
    async def main():
        db = _db(tmp_path)
        db.add_recap_entry(
            user_id="U1", day=_recent_day(), text="shipped the thing", kind="public",
            channel_id="C1", message_ts="1.1",
        )
        settings = SimpleNamespace(ai_enabled=False, owner_user_id="U1")
        old = (runtime.db, runtime.settings, runtime.agent)
        runtime.db, runtime.settings, runtime.agent = db, settings, None
        try:
            text = await weekly.build_weekly()
            assert "shipped the thing" in text
        finally:
            runtime.db, runtime.settings, runtime.agent = old

    asyncio.run(main())


def test_weekly_uses_the_model(tmp_path):
    async def main():
        db = _db(tmp_path)
        db.add_recap_entry(
            user_id="U1", day=_recent_day(), text="shipped", kind="public",
            channel_id="C1", message_ts="1.1",
        )
        settings = SimpleNamespace(ai_enabled=True, owner_user_id="U1")
        agent = SimpleNamespace(complete=AsyncMock(return_value="weekly summary"))
        old = (runtime.db, runtime.settings, runtime.agent)
        runtime.db, runtime.settings, runtime.agent = db, settings, agent
        try:
            assert await weekly.build_weekly() == "weekly summary"
            agent.complete.assert_awaited_once()
        finally:
            runtime.db, runtime.settings, runtime.agent = old

    asyncio.run(main())
