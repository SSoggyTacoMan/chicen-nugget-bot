import asyncio
from unittest.mock import AsyncMock, MagicMock

from bot.slack_stream import ReplySurface, stream_enabled


def _settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    return settings


def test_stream_is_off_by_default_and_opt_in():
    db = MagicMock()
    db.kv_get.return_value = None
    settings = _settings()
    assert stream_enabled(
        db, settings, user_id="U_OWNER", trigger="dm", secret=None, thread_ts="1.1"
    ) is False
    db.kv_get.return_value = "true"
    assert stream_enabled(
        db, settings, user_id="U_OWNER", trigger="dm", secret=None, thread_ts="1.1"
    ) is True
    assert stream_enabled(
        db, settings, user_id="U_ADMIN", trigger="mention", secret=None, thread_ts="1.1"
    ) is True
    assert stream_enabled(
        db, settings, user_id="U1", trigger="dm", secret=None, thread_ts="1.1"
    ) is False
    assert stream_enabled(
        db, settings, user_id="U_OWNER", trigger="dm", secret=object(), thread_ts="1.1"
    ) is False
    assert stream_enabled(
        db, settings, user_id="U_OWNER", trigger="ambient", secret=None, thread_ts="1.1"
    ) is False
    assert stream_enabled(
        db, settings, user_id="U_OWNER", trigger="dm", secret=None, thread_ts=None
    ) is False


def test_stream_start_step_and_stop():
    async def main():
        client = AsyncMock()
        client.chat_startStream.return_value = {"ts": "1.1"}
        surface = ReplySurface(client, "D1", "1.0", enabled=True)
        assert await surface.start() is True
        await surface.step("searching Slack")
        assert await surface.finish("the answer") is True
        client.chat_startStream.assert_awaited_once()
        client.chat_appendStream.assert_awaited_once()
        client.chat_stopStream.assert_awaited_once()
        assert client.chat_stopStream.await_args.kwargs["markdown_text"] == "the answer"

    asyncio.run(main())


def test_stream_failure_falls_back_and_deletes_placeholder():
    async def main():
        client = AsyncMock()
        client.chat_startStream.return_value = {"ts": "1.1"}
        client.chat_stopStream.side_effect = RuntimeError("expired")
        surface = ReplySurface(client, "D1", "1.0", enabled=True)
        assert await surface.start() is True
        assert await surface.finish("the answer") is False
        client.chat_delete.assert_awaited_once()
        assert await surface.finish("again") is False

    asyncio.run(main())


def test_empty_stream_deletes_the_placeholder_instead_of_posting():
    async def main():
        client = AsyncMock()
        client.chat_startStream.return_value = {"ts": "1.1"}
        surface = ReplySurface(client, "D1", "1.0", enabled=True)
        assert await surface.start() is True
        assert await surface.finish() is True
        client.chat_delete.assert_awaited_once()
        client.chat_stopStream.assert_not_awaited()

    asyncio.run(main())


def test_disabled_stream_never_touches_slack():
    async def main():
        client = AsyncMock()
        surface = ReplySurface(client, "D1", "1.0", enabled=False)
        assert await surface.start() is False
        await surface.step("x")
        assert await surface.finish("x") is False
        client.chat_startStream.assert_not_awaited()
        client.chat_appendStream.assert_not_awaited()
        client.chat_stopStream.assert_not_awaited()

    asyncio.run(main())


def test_stream_is_off_when_boi_is_configured():
    from bot.runtime import runtime

    old = runtime.user_id
    runtime.user_id = "U_BOI"
    try:
        db = MagicMock()
        db.kv_get.return_value = "true"
        assert stream_enabled(
            db, _settings(), user_id="U_OWNER", trigger="dm", secret=None, thread_ts="1.1"
        ) is False
    finally:
        runtime.user_id = old


def test_stream_finish_disarms_broadcast_mentions():
    async def main():
        client = AsyncMock()
        client.chat_startStream.return_value = {"ts": "1.1"}
        surface = ReplySurface(client, "D1", "1.0", enabled=True)
        assert await surface.start() is True
        assert await surface.finish("hey <!channel> and <@U999>") is True
        body = client.chat_stopStream.await_args.kwargs["markdown_text"]
        assert "<!channel>" not in body
        assert "@channel" in body

    asyncio.run(main())
