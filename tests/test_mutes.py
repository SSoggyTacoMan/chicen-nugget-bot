import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import conduct, mutes
from bot.features.agent import on_app_mention, on_message
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "mutes.db"))
    db.init()
    return db


def _settings(owner="U_OWNER", admins=("U_ADMIN",)):
    values = SimpleNamespace(
        owner_user_id=owner,
        is_admin=lambda user: user in admins,
        ai_allowed=lambda channel: True,
        slack_bot_token="xoxb-test",
    )
    return values


def test_mute_place_db_round_trip(tmp_path):
    db = _db(tmp_path)
    assert db.is_place_muted("C1") is False
    db.mute_place("C1", kind="channel", created_by="U1")
    assert db.is_place_muted("C1") is True
    assert db.muted_places()[0]["kind"] == "channel"
    assert db.unmute_place("C1") is True
    assert db.is_place_muted("C1") is False


def test_admin_can_mute_and_unmute_a_thread(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        command = {
            "user_id": "U_ADMIN",
            "channel_id": "C1",
            "thread_ts": "1.1",
            "text": "here",
        }
        asyncio.run(conduct.cmd_mute(AsyncMock(), command, client))
        assert db.is_place_muted("1.1")
        assert "thread" in client.chat_postEphemeral.await_args.kwargs["text"]

        client.reset_mock()
        asyncio.run(conduct.cmd_unmute(AsyncMock(), command, client))
        assert not db.is_place_muted("1.1")
        assert "back" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_guest_cannot_quiet_a_place(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        command = {
            "user_id": "U_GUEST",
            "channel_id": "C1",
            "thread_ts": "",
            "text": "here",
        }
        asyncio.run(conduct.cmd_mute(AsyncMock(), command, client))
        assert not db.is_place_muted("C1")
        assert "admin" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_mute_here_resolves_a_channel_by_id(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        asyncio.run(
            conduct.cmd_mute(
                AsyncMock(),
                {
                    "user_id": "U_OWNER",
                    "channel_id": "C_OTHER",
                    "text": "<#C0123456789|plans>",
                },
                client,
            )
        )
        assert db.is_place_muted("C0123456789")
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_on_message_ignores_a_muted_thread(tmp_path):
    db = _db(tmp_path)
    db.mute_place("1.0", kind="thread")
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id)
    runtime.db, runtime.settings = db, _settings()
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        async def run():
            with patch("bot.features.agent._handle_named_mention", AsyncMock()) as named, \
                 patch("bot.features.agent._handle_thread_continuation", AsyncMock()) as thread, \
                 patch("bot.features.agent._maybe_ambient", AsyncMock()) as ambient:
                await on_message(
                    {
                        "channel": "C1",
                        "channel_type": "channel",
                        "thread_ts": "1.0",
                        "user": "U1",
                        "ts": "2.0",
                        "text": "what should we do next?",
                    },
                    AsyncMock(),
                )
            named.assert_not_called()
            thread.assert_not_called()
            ambient.assert_not_called()

        asyncio.run(run())
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_a_real_mention_wakes_a_muted_thread(tmp_path):
    db = _db(tmp_path)
    db.mute_place("1.0", kind="thread")
    old = (
        runtime.db,
        runtime.settings,
        runtime.bot_user_id,
        runtime.user_id,
    )
    runtime.db, runtime.settings = db, _settings()
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        async def run():
            with patch("bot.features.agent._handle_channel", AsyncMock(return_value=True)) as handle, \
                 patch("bot.features.agent.fetch_slack_images", AsyncMock(return_value=[])), \
                 patch("bot.features.agent.transcribe_slack_audio", AsyncMock(return_value=[])):
                await on_app_mention(
                    {
                        "channel": "C1",
                        "channel_type": "channel",
                        "thread_ts": "1.0",
                        "user": "U1",
                        "ts": "2.0",
                        "text": "<@U_BOT> are you back?",
                    },
                    AsyncMock(),
                )
            handle.assert_awaited_once()
            assert not db.is_place_muted("1.0")

        asyncio.run(run())
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_mutes_describe_lists_threads_and_channels(tmp_path):
    db = _db(tmp_path)
    db.mute_place("C1", kind="channel")
    db.mute_place("9.9", kind="thread")
    text = mutes.describe(db)
    assert "<#C1>" in text
    assert "thread `9.9`" in text
    empty = Database(str(tmp_path / "empty.db"))
    empty.init()
    assert "no muted" in mutes.describe(empty)
    empty.close()
