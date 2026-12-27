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


def test_overlong_answer_is_posted_normally_instead_of_cut():
    from bot.slack_stream import MAX_STREAM_CHARS

    async def main():
        client = AsyncMock()
        client.chat_startStream.return_value = {"ts": "1.1"}
        surface = ReplySurface(client, "D1", "1.0", enabled=True)
        await surface.start()
        assert await surface.finish("x" * (MAX_STREAM_CHARS + 1)) is False
        client.chat_delete.assert_awaited_once()
        client.chat_stopStream.assert_not_awaited()

    asyncio.run(main())


def _run_streamed_dm(tmp_path, monkeypatch, client, reply):
    """One owner DM with streaming on; returns what the normal path posted."""
    from types import SimpleNamespace

    from bot.db import Database
    from bot.features import agent as feature
    from bot.runtime import runtime

    db = Database(str(tmp_path / "stream.db"))
    db.init()
    db.kv_set("config:stream_replies", "on")
    settings = _settings()
    settings.dm_ai_allowed.return_value = True
    settings.ai_enabled = True
    old = {k: getattr(runtime, k) for k in ("db", "settings", "agent", "user_id", "user_client")}
    runtime.db, runtime.settings, runtime.user_id, runtime.user_client = db, settings, "", None
    runtime.agent = SimpleNamespace(reply=reply)
    posted = []

    async def chunks(_client, _channel, text, **_kw):
        posted.append(text)
        return ["9.9"]

    monkeypatch.setattr(feature, "_post_chunks", chunks)
    monkeypatch.setattr(feature, "user_retry_after", lambda _user: 0)
    monkeypatch.setattr(feature, "fetch_slack_images", AsyncMock(return_value=[]))
    monkeypatch.setattr(feature, "transcribe_slack_audio", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        feature.dm_chats,
        "route_dm",
        AsyncMock(
            return_value=SimpleNamespace(
                conversation="dm:U_OWNER:1.0", thread_ts="1.0", secret=None,
                text="", redirected=False, chat_ts="1.0", title="",
            )
        ),
    )
    try:
        asyncio.run(
            feature._handle_dm(
                {"user": "U_OWNER", "channel": "D1", "text": "how's the build", "ts": "1.2", "thread_ts": "1.0"},
                client,
            )
        )
    finally:
        for key, value in old.items():
            setattr(runtime, key, value)
    return posted


def _stream_client():
    client = AsyncMock()
    client.chat_startStream.return_value = {"ts": "5.5"}
    return client


def test_streamed_dm_delivers_the_answer(tmp_path, monkeypatch):
    # finish() used to run before finish(answer): it deleted the placeholder,
    # reported success, and the answer was never sent anywhere.
    client = _stream_client()
    posted = _run_streamed_dm(tmp_path, monkeypatch, client, AsyncMock(return_value="build's green"))
    assert client.chat_stopStream.await_args.kwargs["markdown_text"] == "build's green"
    client.chat_delete.assert_not_awaited()
    assert posted == []


def test_streamed_dm_falls_back_when_the_stream_expired(tmp_path, monkeypatch):
    client = _stream_client()
    client.chat_stopStream.side_effect = RuntimeError("message_not_in_streaming_state")
    posted = _run_streamed_dm(tmp_path, monkeypatch, client, AsyncMock(return_value="build's green"))
    assert posted == ["build's green"]
    client.chat_delete.assert_awaited_once()


def test_streamed_dm_with_no_reply_removes_the_placeholder(tmp_path, monkeypatch):
    client = _stream_client()
    posted = _run_streamed_dm(tmp_path, monkeypatch, client, AsyncMock(return_value="[NO_REPLY]"))
    assert posted == []
    client.chat_delete.assert_awaited_once()
    client.chat_stopStream.assert_not_awaited()
