import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.runtime import runtime
from bot.user_gateway import UserGateway, _last_thread


@pytest.fixture(autouse=True)
def _restore_runtime_after_each_test():
    old = (
        runtime.agent,
        runtime.db,
        runtime.settings,
        runtime.bot_user_id,
        runtime.user_id,
        runtime.gate,
    )
    yield
    (
        runtime.agent,
        runtime.db,
        runtime.settings,
        runtime.bot_user_id,
        runtime.user_id,
        runtime.gate,
    ) = old


def test_user_gateway_init():
    gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=AsyncMock())
    assert gw.token == "xoxc-test"
    assert gw.cookie == "xoxd-test"
    assert gw.user_id == "U_ALT"
    assert not gw._running


def test_user_gateway_typing_context():
    async def run():
        mock_ws = AsyncMock()
        mock_ws.closed = False
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT")
        gw._ws = mock_ws

        async with gw.typing("C_TEST", thread_ts="123.456"):
            await asyncio.sleep(0.05)

        assert mock_ws.send_json.called
        call_args = mock_ws.send_json.call_args[0][0]
        assert call_args["type"] == "typing"
        assert call_args["channel"] == "C_TEST"
        assert call_args["thread_ts"] == "123.456"

    asyncio.run(run())


def test_user_gateway_handle_reconnect_and_ping():
    async def run():
        mock_ws = AsyncMock()
        mock_ws.closed = False
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT")
        gw._ws = mock_ws

        # reconnect_url
        await gw._handle_event({"type": "reconnect_url", "url": "wss://reconnect.slack.com/fast"})
        assert gw._reconnect_url == "wss://reconnect.slack.com/fast"

        # ping frame
        await gw._handle_event({"type": "ping", "id": 1234})
        mock_ws.send_json.assert_called_with({"type": "pong", "reply_to": 1234})

    asyncio.run(run())


def test_user_gateway_rejects_foreign_urls_and_redacts_tokens():
    from bot.user_gateway import _redact_gateway_error, _safe_ws_url

    assert _safe_ws_url("wss://wss-primary.slack.com/link/?token=x")
    assert not _safe_ws_url("wss://evil.example/link/?token=x")
    assert not _safe_ws_url("https://slack.com/not-a-websocket")
    assert "secret" not in _redact_gateway_error(
        "403 for url wss://x.slack.com/?token=secret&foo=1"
    )

    async def run():
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT")
        await gw._handle_event(
            {"type": "reconnect_url", "url": "wss://evil.example/?token=leak"}
        )
        assert gw._reconnect_url is None

    asyncio.run(run())


def test_user_gateway_handle_event_filters():
    async def run():
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT")
        runtime.bot_user_id = "U_BOT"

        # Non-message
        await gw._handle_event({"type": "presence_change"})

        # Subtype bot_message
        await gw._handle_event({"type": "message", "subtype": "bot_message", "channel": "D1", "user": "U_OWNER"})

        # Bot id present
        await gw._handle_event({"type": "message", "bot_id": "B123", "channel": "D1", "user": "U_OTHER"})

        # Bot account message loop suppression
        await gw._handle_event({"type": "message", "channel": "D1", "user": "U_BOT"})

        # Own message
        await gw._handle_event({"type": "message", "channel": "D1", "user": "U_ALT"})

        # Non-DM and not mentioning alt
        await gw._handle_event({"type": "message", "channel": "C1", "user": "U_OWNER", "text": "hello"})

    asyncio.run(run())


def test_user_gateway_deduplication():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="pong")
        runtime.agent = mock_agent

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "ping",
            "ts": "555.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
                assert mock_agent.reply.call_count == 1

                # Replay identical event ts
                await gw._handle_event(event)
                assert mock_agent.reply.call_count == 1
        finally:
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_channel_mention():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="channel mention response")
        old_agent, old_db = runtime.agent, runtime.db
        runtime.agent = mock_agent

        mock_db = MagicMock()
        runtime.db = mock_db

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": "<@U_ALT> follow up question here",
            "ts": "200.002",
            "thread_ts": "200.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)

            mock_agent.reply.assert_called_once()
            call_kwargs = mock_agent.reply.call_args[1]
            assert call_kwargs["trigger"] == "mention"
            assert call_kwargs["safety_review"] is True
            assert call_kwargs["thread_ts"] == "200.000"
            mock_db.mark_thread.assert_called_with("C_TEST", "200.000", owner="user")
            mock_client.chat_postMessage.assert_called_once()
            assert mock_client.chat_postMessage.call_args[1]["unfurl_links"] is False
        finally:
            runtime.agent, runtime.db, runtime.settings = (
                old_agent,
                old_db,
                old_settings,
            )

    asyncio.run(run())


def test_user_gateway_respects_a_muted_place(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_mute.db"))
        db.init()
        db.mute_place("C_TEST", kind="channel")

        mock_client = AsyncMock()
        gw = UserGateway(
            token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client
        )
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="reply")
        old_agent, old_db, old_settings = runtime.agent, runtime.db, runtime.settings
        runtime.agent, runtime.db = mock_agent, db
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])), \
                 patch("bot.user_gateway.transcribe_slack_audio", AsyncMock(return_value=[])):
                await gw._handle_event(
                    {
                        "type": "message",
                        "channel": "C_TEST",
                        "user": "U_OWNER",
                        "text": "just chatter",
                        "ts": "300.001",
                    }
                )
                mock_agent.reply.assert_not_called()

                await gw._handle_event(
                    {
                        "type": "message",
                        "channel": "C_TEST",
                        "user": "U_OWNER",
                        "text": "<@U_ALT> are you back?",
                        "ts": "300.002",
                    }
                )
            mock_agent.reply.assert_called_once()
            assert not db.is_place_muted("C_TEST")
        finally:
            runtime.agent, runtime.db, runtime.settings = (
                old_agent,
                old_db,
                old_settings,
            )
            db.close()

    asyncio.run(run())


def test_user_gateway_mpim_mention():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="group dm reply")
        runtime.agent = mock_agent

        mock_db = MagicMock()
        runtime.db = mock_db

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.is_admin.return_value = False
        mock_settings.ai_enabled = True
        # Group DMs are allowed even when AI_CHANNELS is restrictive.
        mock_settings.ai_allowed.return_value = False
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "G_TEST",
            "channel_type": "mpim",
            "user": "U_GUEST",
            "text": "<@U_ALT> can you check this",
            "ts": "210.002",
            "thread_ts": "210.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)

            mock_agent.reply.assert_called_once()
            call_kwargs = mock_agent.reply.call_args[1]
            assert call_kwargs["safety_review"] is True
            assert call_kwargs["trigger"] == "mpim_mention"
            assert call_kwargs["conversation"] == "user_mpim:G_TEST"
            assert call_kwargs["is_mpim"] is True
            assert call_kwargs["thread_ts"] == "210.000"
            mock_db.mark_thread.assert_called_with("G_TEST", "210.000", owner="user")
            mock_client.chat_postMessage.assert_called_once()
            assert mock_client.chat_postMessage.call_args[1]["thread_ts"] == "210.000"
        finally:
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_honors_explicit_no_reply():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="got it.")
        runtime.agent = mock_agent

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.is_admin.return_value = False
        mock_settings.ai_enabled = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "pls dont respond to this chicken",
            "ts": "120.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            mock_agent.reply.assert_not_called()
            mock_client.chat_postMessage.assert_not_called()
        finally:
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_handle_dm_success():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_ws = AsyncMock()
        mock_ws.closed = False
        gw._ws = mock_ws

        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="hello back <!channel>")
        runtime.agent = mock_agent

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.is_admin.return_value = False
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "hey what's up",
            "ts": "100.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)

            mock_agent.reply.assert_called_once()
            assert mock_agent.reply.call_args[1]["safety_review"] is False
            mock_client.chat_postMessage.assert_called_once()
            call_kw = mock_client.chat_postMessage.call_args[1]
            assert call_kw["channel"] == "D_TEST"
            assert "@channel" in call_kw["text"]
            assert "<!channel>" not in call_kw["text"]
            assert call_kw["unfurl_links"] is False
            assert call_kw["unfurl_media"] is False
        finally:
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_dm_threads_stay_in_thread():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)

        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="thread reply")
        runtime.agent = mock_agent

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.owner_user_id = "U_OWNER"
        mock_settings.is_admin.return_value = False
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        top_level = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "top level dm",
            "ts": "100.000",
        }
        threaded = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "in a dm thread",
            "ts": "100.002",
            "thread_ts": "100.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(top_level)
                await gw._handle_event(threaded)

            reply_calls = mock_agent.reply.call_args_list
            assert reply_calls[0][1]["thread_ts"] is None
            assert reply_calls[1][1]["thread_ts"] == "100.000"

            posts = mock_client.chat_postMessage.call_args_list
            assert posts[0][1]["thread_ts"] is None
            assert posts[1][1]["thread_ts"] == "100.000"
        finally:
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_ignores_bot_owned_thread(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_threads.db"))
        db.init()
        db.mark_thread("C_TEST", "200.000", owner="bot")

        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()

        old_agent = runtime.agent
        old_db = runtime.db
        old_settings = runtime.settings
        runtime.agent = mock_agent
        runtime.db = db

        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": "follow up question here",
            "ts": "200.002",
            "thread_ts": "200.000",
        }
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            mock_agent.reply.assert_not_called()
        finally:
            runtime.agent = old_agent
            runtime.db = old_db
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_ignores_unmentioned_channel_messages(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_unknown_thread.db"))
        db.init()
        old_db, old_user_client = runtime.db, runtime.user_client
        runtime.db = db
        runtime.user_client = None
        _last_thread.clear()

        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        runtime.agent = mock_agent

        old_settings = runtime.settings
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_ALICE",
            "text": "regular channel chatter or thread message",
            "ts": "300.002",
            "thread_ts": "300.000",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            mock_agent.reply.assert_not_called()
        finally:
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings

    asyncio.run(run())


def _followup_thread(messages):
    """A thread reply event plus the replies slack would return for it."""
    return (
        {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": messages[-1]["text"],
            "ts": messages[-1]["ts"],
            "thread_ts": messages[0]["ts"],
        },
        {"messages": messages},
    )


def test_user_gateway_follows_up_in_its_own_thread(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_followup.db"))
        db.init()
        db.mark_thread("C_TEST", "500.000", owner="user")
        _last_thread.clear()

        event, replies = _followup_thread(
            [
                {"user": "U_OWNER", "text": "<@U_ALT> advice?", "ts": "500.000"},
                {"user": "U_ALT", "text": "what's the situation?", "ts": "500.001"},
                {
                    "user": "U_OWNER",
                    "text": "should i buy gta 6? i have 500 hours on gta v so i know i will like it",
                    "ts": "500.002",
                },
            ]
        )
        mock_client = AsyncMock()
        mock_client.conversations_replies = AsyncMock(return_value=replies)
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="buy it")
        runtime.agent = mock_agent

        old_db, old_user_client, old_settings = runtime.db, runtime.user_client, runtime.settings
        runtime.db = db
        runtime.user_client = None
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        mock_settings.ai_thread_cooldown = 0
        mock_settings.bot_name = "Chicen Nugget Bot"
        runtime.settings = mock_settings

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)

            mock_agent.reply.assert_called_once()
            kwargs = mock_agent.reply.call_args[1]
            assert kwargs["trigger"] == "thread_followup"
            assert kwargs["thread_ts"] == "500.000"
            assert "advice?" in kwargs["context"]
            mock_client.chat_postMessage.assert_called_once()
            assert mock_client.chat_postMessage.call_args[1]["thread_ts"] == "500.000"
            assert db.is_thread("C_TEST", "500.000", owner="user")
        finally:
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_thread_followup_respects_cooldown(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_cooldown.db"))
        db.init()
        db.mark_thread("C_TEST", "510.000", owner="user")

        event, replies = _followup_thread(
            [
                {"user": "U_ALT", "text": "what's the situation?", "ts": "510.000"},
                {"user": "U_OWNER", "text": "can you check this build error for me", "ts": "510.002"},
            ]
        )
        mock_client = AsyncMock()
        mock_client.conversations_replies = AsyncMock(return_value=replies)
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="on it")
        runtime.agent = mock_agent

        old_db, old_user_client, old_settings = runtime.db, runtime.user_client, runtime.settings
        runtime.db = db
        runtime.user_client = None
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        mock_settings.ai_thread_cooldown = 120
        mock_settings.bot_name = "Chicen Nugget Bot"
        runtime.settings = mock_settings

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
                mock_agent.reply.assert_called_once()

                # Same thread again inside the cooldown window stays quiet.
                mock_agent.reply.reset_mock()
                await gw._handle_event({**event, "ts": "510.003", "text": "any update on that?"})
            mock_agent.reply.assert_not_called()
        finally:
            _last_thread.clear()
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_followup_steps_back_when_bot_spoke_last(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_dual.db"))
        db.init()
        db.mark_thread("C_TEST", "800.000", owner="bot")
        db.mark_thread("C_TEST", "800.000", owner="user")
        _last_thread.clear()

        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": "can you check the diff too",
            "ts": "800.003",
            "thread_ts": "800.000",
        }
        replies = {
            "messages": [
                {"user": "U_ALT", "text": "here's the answer", "ts": "800.000"},
                {"user": "U_BOT", "text": "want me to check the diff?", "ts": "800.002"},
            ]
        }
        mock_client = AsyncMock()
        mock_client.conversations_replies = AsyncMock(return_value=replies)
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        runtime.agent = mock_agent

        old_db, old_user_client, old_settings = runtime.db, runtime.user_client, runtime.settings
        old_bot = runtime.bot_user_id
        runtime.db = db
        runtime.user_client = None
        runtime.bot_user_id = "U_BOT"
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        mock_settings.ai_thread_cooldown = 0
        runtime.settings = mock_settings

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            mock_agent.reply.assert_not_called()
        finally:
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings
            runtime.bot_user_id = old_bot

    asyncio.run(run())


def test_user_gateway_followup_not_blocked_on_fresh_host(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "gw_fresh_boot.db"))
        db.init()
        db.mark_thread("C_TEST", "520.000", owner="user")
        _last_thread.clear()

        event, replies = _followup_thread(
            [
                {"user": "U_ALT", "text": "what's the situation?", "ts": "520.000"},
                {"user": "U_OWNER", "text": "can you check this build error for me", "ts": "520.002"},
            ]
        )
        mock_client = AsyncMock()
        mock_client.conversations_replies = AsyncMock(return_value=replies)
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="on it")
        runtime.agent = mock_agent

        old_db, old_user_client, old_settings = runtime.db, runtime.user_client, runtime.settings
        runtime.db = db
        runtime.user_client = None
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        mock_settings.ai_thread_cooldown = 120
        runtime.settings = mock_settings

        try:
            # A host that booted 5 seconds ago: monotonic() is tiny, so an unseen
            # thread must not be mistaken for one that just replied.
            with patch("bot.user_gateway.time.monotonic", return_value=5.0), \
                 patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            mock_agent.reply.assert_called_once()
        finally:
            _last_thread.clear()
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings

    asyncio.run(run())


def test_user_gateway_mention_gets_channel_context():
    async def run():
        mock_client = AsyncMock()
        mock_client.conversations_history = AsyncMock(
            return_value={
                "messages": [
                    {
                        "user": "U_OWNER",
                        "text": "<!channel> sorry for ping but should i buy gta 6?",
                        "ts": "600.000",
                    }
                ]
            }
        )
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="yes")
        runtime.agent = mock_agent

        old_db, old_user_client, old_settings = runtime.db, runtime.user_client, runtime.settings
        runtime.db = None
        runtime.user_client = None
        mock_settings = MagicMock()
        mock_settings.ai_enabled = True
        mock_settings.ai_allowed.return_value = True
        runtime.settings = mock_settings

        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": f"<@{gw.user_id}> advice?",
            "ts": "600.001",
        }

        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)

            mock_agent.reply.assert_called_once()
            kwargs = mock_agent.reply.call_args[1]
            assert kwargs["trigger"] == "mention"
            assert "gta 6" in kwargs["context"]
        finally:
            runtime.db = old_db
            runtime.user_client = old_user_client
            runtime.settings = old_settings

    asyncio.run(run())


def _gateway_with_db(tmp_path, name):
    from bot.db import Database

    db = Database(str(tmp_path / f"{name}.db"))
    db.init()
    mock_client = AsyncMock()
    gw = UserGateway(
        token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client
    )
    agent = AsyncMock()
    agent.reply = AsyncMock(return_value="hello back")
    return db, mock_client, gw, agent


def test_user_gateway_honors_a_standing_optout(tmp_path):
    async def run():
        db, client, gw, agent = _gateway_with_db(tmp_path, "gw_muted")
        db.opt_out("U_OWNER", source="command")
        old_db, old_agent, old_settings = runtime.db, runtime.agent, runtime.settings
        runtime.db, runtime.agent = db, agent
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.ai_enabled = True
        settings.is_admin.return_value = False
        runtime.settings = settings
        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "are you there?",
            "ts": "900.001",
        }
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            # Muting must silence boi too: the owner is the person being bothered.
            agent.reply.assert_not_called()
            client.chat_postMessage.assert_not_called()
        finally:
            runtime.db, runtime.agent, runtime.settings = old_db, old_agent, old_settings

    asyncio.run(run())


def test_user_gateway_unmute_restores_replies(tmp_path):
    async def run():
        db, client, gw, agent = _gateway_with_db(tmp_path, "gw_unmute")
        db.opt_out("U_OWNER", source="command")
        old_db, old_agent, old_settings = runtime.db, runtime.agent, runtime.settings
        runtime.db, runtime.agent = db, agent
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.ai_enabled = True
        settings.is_admin.return_value = False
        runtime.settings = settings
        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "unmute",
            "ts": "900.002",
        }
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            assert db.is_opted_out("U_OWNER") is False
            client.chat_postMessage.assert_called_once()
            assert "back." in client.chat_postMessage.call_args[1]["text"]
            agent.reply.assert_not_called()
        finally:
            runtime.db, runtime.agent, runtime.settings = old_db, old_agent, old_settings

    asyncio.run(run())


def test_user_gateway_records_leave_me_alone(tmp_path):
    async def run():
        db, client, gw, agent = _gateway_with_db(tmp_path, "gw_leave")
        old_db, old_agent, old_settings = runtime.db, runtime.agent, runtime.settings
        runtime.db, runtime.agent = db, agent
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.ai_enabled = True
        settings.is_admin.return_value = False
        runtime.settings = settings
        event = {
            "type": "message",
            "channel": "D_TEST",
            "user": "U_OWNER",
            "text": "please leave me alone for now",
            "ts": "900.003",
        }
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(event)
            assert db.is_opted_out("U_OWNER") is True
            client.chat_postMessage.assert_called_once()
            assert "leave you alone" in client.chat_postMessage.call_args[1]["text"]
            agent.reply.assert_not_called()
        finally:
            runtime.db, runtime.agent, runtime.settings = old_db, old_agent, old_settings

    asyncio.run(run())


def _dm_settings():
    mock_settings = MagicMock()
    mock_settings.owner_user_id = "U_OWNER"
    mock_settings.is_admin.return_value = False
    mock_settings.ai_enabled = True
    mock_settings.ai_allowed.return_value = True
    return mock_settings


class _AlreadyReacted(Exception):
    def __init__(self):
        super().__init__("already_reacted")
        self.response = {"ok": False, "error": "already_reacted"}


def test_user_gateway_skips_message_claimed_by_another_process():
    """A second boi process with the same token must not answer again."""

    async def run():
        mock_client = AsyncMock()
        mock_client.reactions_add.side_effect = _AlreadyReacted()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="hi")
        old_agent, old_settings = runtime.agent, runtime.settings
        runtime.agent = mock_agent
        runtime.settings = _dm_settings()
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(
                    {"type": "message", "channel": "D_TEST", "user": "U_OWNER", "text": "hey", "ts": "200.000"}
                )
            mock_agent.reply.assert_not_called()
            mock_client.chat_postMessage.assert_not_called()
        finally:
            runtime.agent, runtime.settings = old_agent, old_settings

    asyncio.run(run())


def test_user_gateway_claims_then_releases_around_reply():
    async def run():
        mock_client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="hi")
        old_agent, old_settings = runtime.agent, runtime.settings
        runtime.agent = mock_agent
        runtime.settings = _dm_settings()
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(
                    {"type": "message", "channel": "D_TEST", "user": "U_OWNER", "text": "hey", "ts": "201.000"}
                )
            mock_client.reactions_add.assert_awaited_once_with(channel="D_TEST", timestamp="201.000", name="eyes")
            mock_agent.reply.assert_called_once()
            mock_client.chat_postMessage.assert_called_once()
            mock_client.reactions_remove.assert_awaited_once_with(channel="D_TEST", timestamp="201.000", name="eyes")
        finally:
            runtime.agent, runtime.settings = old_agent, old_settings

    asyncio.run(run())


def test_user_gateway_claim_failure_still_replies():
    """A missing reactions scope must not silence boi."""

    async def run():
        mock_client = AsyncMock()
        err = Exception("missing_scope")
        err.response = {"ok": False, "error": "missing_scope"}
        mock_client.reactions_add.side_effect = err
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=mock_client)
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="hi")
        old_agent, old_settings = runtime.agent, runtime.settings
        runtime.agent = mock_agent
        runtime.settings = _dm_settings()
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])):
                await gw._handle_event(
                    {"type": "message", "channel": "D_TEST", "user": "U_OWNER", "text": "hey", "ts": "202.000"}
                )
            mock_agent.reply.assert_called_once()
        finally:
            runtime.agent, runtime.settings = old_agent, old_settings

    asyncio.run(run())


def test_user_gateway_channel_reply_is_delivered_as_boi_by_the_app():
    from types import SimpleNamespace

    async def run():
        bot_client = AsyncMock()
        bot_client.token = "xoxb-test"
        bot_client.chat_postMessage = AsyncMock(
            return_value=SimpleNamespace(data={"ts": "201.001"})
        )
        user_client = AsyncMock()
        user_client.token = "xoxc-test"
        gw = UserGateway(
            token="xoxc-test",
            cookie="xoxd-test",
            user_id="U_ALT",
            user_client=user_client,
        )
        mock_agent = AsyncMock()
        mock_agent.reply = AsyncMock(return_value="channel mention response")
        old = (
            runtime.agent,
            runtime.db,
            runtime.settings,
            runtime.client,
            runtime.user_id,
            runtime.bot_user_id,
        )
        runtime.agent = mock_agent
        runtime.db = MagicMock()
        runtime.client = bot_client
        runtime.user_id = "U_ALT"
        runtime.bot_user_id = "U_BOT"
        runtime.settings = MagicMock()
        runtime.settings.owner_user_id = "U_OWNER"
        runtime.settings.ai_enabled = True
        runtime.settings.ai_allowed.return_value = True
        event = {
            "type": "message",
            "channel": "C_TEST",
            "user": "U_OWNER",
            "text": "<@U_ALT> what do you think",
            "ts": "201.002",
            "thread_ts": "201.000",
        }
        try:
            with patch(
                "bot.boi_delivery.user_display",
                AsyncMock(
                    return_value={
                        "username": "Chicen Nugget Boi",
                        "icon_url": "https://example.com/boi.png",
                    }
                ),
            ), patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])), patch(
                "bot.user_gateway.transcribe_slack_audio", AsyncMock(return_value=[])
            ):
                await gw._handle_event(event)

            bot_client.chat_postMessage.assert_awaited_once()
            kwargs = bot_client.chat_postMessage.call_args.kwargs
            assert kwargs["text"] == "channel mention response"
            assert kwargs["username"] == "Chicen Nugget Boi"
            assert kwargs["icon_url"] == "https://example.com/boi.png"
            assert kwargs["thread_ts"] == "201.000"
            user_client.chat_postMessage.assert_not_awaited()
        finally:
            (
                runtime.agent,
                runtime.db,
                runtime.settings,
                runtime.client,
                runtime.user_id,
                runtime.bot_user_id,
            ) = old

    asyncio.run(run())


def test_boi_stays_out_of_a_shared_thread_the_app_answered_last(tmp_path):
    from bot.db import Database

    async def run():
        db = Database(str(tmp_path / "shared_thread.db"))
        db.init()
        db.mark_thread("C_TEST", "1.0", owner="user")
        db.mark_thread("C_TEST", "1.0", owner="bot")
        user_client = AsyncMock()
        user_client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {"user": "U_OWNER", "ts": "1.1", "text": "question"},
                    {
                        "bot_id": "B1",
                        "username": "Chicen Nugget Boi",
                        "ts": "1.2",
                        "text": "answer from the app",
                    },
                    {"user": "U_OWNER", "ts": "1.3", "text": "what about the other one?"},
                ]
            }
        )
        gw = UserGateway(
            token="xoxc-test",
            cookie="xoxd-test",
            user_id="U_ALT",
            user_client=user_client,
        )
        agent = AsyncMock()
        agent.reply = AsyncMock(return_value="should not answer")
        old = (
            runtime.agent,
            runtime.db,
            runtime.settings,
            runtime.bot_user_id,
            runtime.user_id,
        )
        runtime.agent = agent
        runtime.db = db
        runtime.bot_user_id = "U_BOT"
        runtime.user_id = "U_ALT"
        runtime.settings = MagicMock()
        runtime.settings.owner_user_id = "U_OWNER"
        runtime.settings.ai_enabled = True
        runtime.settings.ai_allowed.return_value = True
        runtime.settings.ai_thread_cooldown = 0
        try:
            await gw._handle_event(
                {
                    "type": "message",
                    "channel": "C_TEST",
                    "channel_type": "channel",
                    "user": "U_OWNER",
                    "text": "what about the other one?",
                    "ts": "1.3",
                    "thread_ts": "1.0",
                }
            )
            agent.reply.assert_not_awaited()
        finally:
            (
                runtime.agent,
                runtime.db,
                runtime.settings,
                runtime.bot_user_id,
                runtime.user_id,
            ) = old
            db.close()

    asyncio.run(run())


def _boi_turn(reply, during=None):
    """Run one owner DM through boi; ``during`` runs while the turn is in flight."""

    async def run():
        client = AsyncMock()
        gw = UserGateway(token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=client)
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.ai_enabled = True
        old = (runtime.settings, runtime.agent)
        runtime.settings, runtime.agent = settings, MagicMock(reply=reply)
        event = {"type": "message", "channel": "D_T", "user": "U_OWNER", "text": "dig into this", "ts": "7.0"}
        try:
            with patch("bot.user_gateway.fetch_slack_images", AsyncMock(return_value=[])), \
                 patch("bot.user_gateway.user_retry_after", return_value=0):
                task = asyncio.create_task(gw._handle_event(event))
                if during is not None:
                    await during()
                await task
        finally:
            runtime.settings, runtime.agent = old
        return client

    return asyncio.run(run())


def test_stop_cancels_a_boi_turn_without_an_error_message():
    from bot.ai.turns import registry

    registry.reset()

    async def forever(**_kwargs):
        await asyncio.Event().wait()

    async def stop():
        for _ in range(200):
            if registry.all():
                break
            await asyncio.sleep(0.01)
        assert registry.cancel_for(channel_id="D_T", thread_ts=None, user_id="U_OWNER") == 1

    client = _boi_turn(forever, stop)
    client.chat_postMessage.assert_not_awaited()
    client.reactions_remove.assert_awaited_once()
    assert registry.all() == []


def test_boi_crash_tells_the_owner_where_to_look():
    client = _boi_turn(AsyncMock(side_effect=RuntimeError("boom")))
    text = client.chat_postMessage.await_args.kwargs["text"]
    assert "didn't go through" in text and "/nugget doctor" in text
    assert "boom" not in text
