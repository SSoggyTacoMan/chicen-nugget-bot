import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.ai.turns import registry
from bot.features.stop import cmd_stop, maybe_stop_turn
from bot.runtime import runtime
from bot.utils.text import stop_request_kind


@pytest.fixture(autouse=True)
def isolated_stop_claims(monkeypatch):
    monkeypatch.setattr("bot.features.stop._seen_stops", {})


def test_stop_parser_rejects_human_mentions_and_long_tail():
    import time

    assert stop_request_kind("<@U_HUMAN> stop", bot_user_id="U_BOT") is None
    started = time.monotonic()
    assert stop_request_kind("stop " + "please " * 200 + " x") is None
    assert time.monotonic() - started < 1.0


def test_duplicate_stop_delivers_only_one_ack(monkeypatch):
    monkeypatch.setattr(runtime, "settings", _fake_settings())
    cancel = MagicMock(return_value=1)
    monkeypatch.setattr(registry, "cancel_for", cancel)
    client = AsyncMock()
    event = {"channel": "C_DUP", "ts": "99.2", "user": "U1", "text": "chicen stop"}

    async def run():
        assert await maybe_stop_turn(event, client) is True
        assert await maybe_stop_turn(dict(event), client) is True

    asyncio.run(run())
    cancel.assert_called_once()
    client.chat_postEphemeral.assert_awaited_once()


def test_stop_event_is_claimed_once_across_listeners():
    from bot.features.stop import claim_stop

    event = {"channel": "C_DEDUP", "ts": "99.1"}
    assert claim_stop(event) is True
    assert claim_stop(dict(event)) is False


def test_stop_cancels_the_callers_turn():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await started.wait()
        registry.register(
            "ch:C1:1.2",
            task,
            user_id="U1",
            channel_id="C1",
            thread_ts="1.2",
        )

        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
        old = runtime.settings
        runtime.settings = settings
        try:
            client = AsyncMock()
            ack = AsyncMock()
            await cmd_stop(
                ack,
                {
                    "user_id": "U1",
                    "channel_id": "C1",
                    "thread_ts": "1.2",
                    "text": "",
                },
                client,
            )
            ack.assert_awaited_once()
            with pytest.raises(asyncio.CancelledError):
                await task
            client.chat_postEphemeral.assert_awaited_once()
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "stopped 1 turn" in text
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_stop_says_nothing_is_running():
    async def main():
        registry.reset()
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = False
        old = runtime.settings
        runtime.settings = settings
        try:
            client = AsyncMock()
            await cmd_stop(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": ""},
                client,
            )
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "nothing is running" in text
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_non_admin_cannot_stop_someone_else():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await started.wait()
        registry.register(
            "ch:C1:2.2",
            task,
            user_id="U1",
            channel_id="C1",
            thread_ts="2.2",
        )
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = False
        old = runtime.settings
        runtime.settings = settings
        try:
            client = AsyncMock()
            await cmd_stop(
                AsyncMock(),
                {"user_id": "U2", "channel_id": "C1", "text": ""},
                client,
            )
            assert task.cancelled() is False
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "nothing is running" in text
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


@pytest.mark.parametrize(
    "text,expected",
    [
        ("chicen stop", "addressed"),
        ("nugget stop", "addressed"),
        ("boi stop", "addressed"),
        ("chicen nugget stop", "addressed"),
        ("<@U_BOT> stop", "addressed"),
        ("<@U_BOI> cancel that", "addressed"),
        ("hey chicen please stop", "addressed"),
        ("chicen can you stop", "addressed"),
        ("stop", "bare"),
        ("stahp", "bare"),
        ("nvm that", "bare"),
        ("never mind", "bare"),
        ("cancel it please", "bare"),
        ("enough", "bare"),
        ("shut up", "bare"),
        ("stop working", "bare"),
        ("forget it", "bare"),
        ("that's enough", "bare"),
        ("can you stop", "bare"),
        ("please stop that", "bare"),
        # not stop requests
        ("stop the bot", None),
        ("stop by later", None),
        ("chicen can you make an emoji", None),
        ("don't stop", None),
        ("i can't stop laughing", None),
        ("stop messaging me", None),
        ("", None),
        ("chicen", None),
    ],
)
def test_stop_request_kind(text, expected):
    assert stop_request_kind(text, bot_user_id="U_BOT", assistant_user_id="U_BOI") == expected


def _fake_settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    return settings


def _running_turn(conversation, **kwargs):
    async def work():
        await asyncio.Event().wait()

    task = asyncio.create_task(work())
    registry.register(conversation, task, **kwargs)
    return task


def test_message_stop_cancels_in_thread():
    async def main():
        registry.reset()
        task = _running_turn(
            "ch:C1:1.2", user_id="U1", channel_id="C1", thread_ts="1.2"
        )
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "thread_ts": "1.2",
                    "ts": "9.9",
                    "text": "chicen stop",
                },
                client,
            )
            assert handled is True
            with pytest.raises(asyncio.CancelledError):
                await task
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "stopped 1 turn" in text
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_message_stop_at_channel_root_cancels_channel_turns():
    async def main():
        registry.reset()
        task = _running_turn(
            "ch:C1:1.2", user_id="U1", channel_id="C1", thread_ts="1.2"
        )
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "9.9",
                    "text": "chicen stop",
                },
                client,
            )
            assert handled is True
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_bare_stop_at_channel_root_is_ignored():
    async def main():
        registry.reset()
        task = _running_turn(
            "ch:C1:1.2", user_id="U1", channel_id="C1", thread_ts="1.2"
        )
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "9.9",
                    "text": "stop",
                },
                client,
            )
            assert handled is False
            assert task.cancelled() is False
            client.chat_postEphemeral.assert_not_awaited()
        finally:
            task.cancel()
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_bare_stop_in_dm_cancels_turn():
    async def main():
        registry.reset()
        task = _running_turn("dm:U1", user_id="U1", channel_id="D1", thread_ts=None)
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "D1",
                    "channel_type": "im",
                    "ts": "9.9",
                    "text": "stop",
                },
                client,
                addressed_room=True,
            )
            assert handled is True
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_bare_stop_in_thread_with_nothing_running_falls_through():
    async def main():
        registry.reset()
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "thread_ts": "1.2",
                    "ts": "9.9",
                    "text": "stop",
                },
                client,
            )
            assert handled is False
            client.chat_postEphemeral.assert_not_awaited()
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_addressed_stop_with_nothing_running_says_so():
    async def main():
        registry.reset()
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "9.9",
                    "text": "chicen stop",
                },
                client,
            )
            assert handled is True
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "nothing is running" in text
        finally:
            runtime.settings = old
            registry.reset()

    asyncio.run(main())


def test_non_admin_cannot_stop_someone_else_by_message():
    async def main():
        registry.reset()
        task = _running_turn(
            "ch:C1:1.2", user_id="U1", channel_id="C1", thread_ts="1.2"
        )
        old = runtime.settings
        runtime.settings = _fake_settings()
        try:
            client = AsyncMock()
            handled = await maybe_stop_turn(
                {
                    "user": "U2",
                    "channel": "C1",
                    "channel_type": "channel",
                    "thread_ts": "1.2",
                    "ts": "9.9",
                    "text": "chicen stop",
                },
                client,
            )
            assert handled is True
            assert task.cancelled() is False
            text = client.chat_postEphemeral.await_args.kwargs["text"]
            assert "nothing is running" in text
        finally:
            task.cancel()
            runtime.settings = old
            registry.reset()

    asyncio.run(main())
