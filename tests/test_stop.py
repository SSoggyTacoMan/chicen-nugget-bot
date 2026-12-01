import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.ai.turns import registry
from bot.features.stop import cmd_stop
from bot.runtime import runtime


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
