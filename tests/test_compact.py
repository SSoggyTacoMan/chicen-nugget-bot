import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import compact
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "compact.db"))
    db.init()
    return db


def test_compact_history_keeps_summary_and_tail(tmp_path):
    db = _db(tmp_path)
    for i in range(10):
        db.add_message("dm:U1", "user", "U1", f"message {i}")
    removed = db.compact_history("dm:U1", "we decided to ship it", keep=3)
    assert removed == 10
    history = db.history("dm:U1", 10)
    assert "compacted earlier context" in history[0]["text"]
    assert "we decided to ship it" in history[0]["text"]
    assert [row["text"] for row in history[1:]] == ["message 7", "message 8", "message 9"]


def test_compact_command(tmp_path):
    async def main():
        db = _db(tmp_path)
        for i in range(10):
            db.add_message("dm:U1", "user", "U1", f"message {i}")
        settings = SimpleNamespace(
            owner_user_id="U1", ai_enabled=True, is_admin=lambda _u: False,
            admin_private_access=False,
        )
        agent = SimpleNamespace(complete=AsyncMock(return_value="summary"))
        old = (runtime.db, runtime.settings, runtime.agent)
        runtime.db, runtime.settings, runtime.agent = db, settings, agent
        try:
            client = AsyncMock()
            await compact.cmd_compact(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "D1", "thread_ts": "", "text": ""},
                client,
            )
            agent.complete.assert_awaited_once()
            assert "compacted" in client.chat_postEphemeral.await_args.kwargs["text"]
            assert "summary" in db.history("dm:U1", 10)[0]["text"]
        finally:
            runtime.db, runtime.settings, runtime.agent = old

    asyncio.run(main())
