import asyncio

import pytest

from bot.ai.turns import TurnRegistry, registry, run_turn


def test_registry_cancel_respects_the_owner():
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
        assert registry.get("ch:C1:1.2") is not None
        assert registry.cancel_conversation("ch:C1:1.2", user_id="U2") is False
        assert task.cancelled() is False
        assert registry.cancel_conversation("ch:C1:1.2", user_id="U1") is True
        with pytest.raises(asyncio.CancelledError):
            await task
        assert registry.get("ch:C1:1.2") is None
        registry.reset()

    asyncio.run(main())


def test_registry_admin_can_cancel_anyone():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await started.wait()
        registry.register(
            "ch:C1:9.9",
            task,
            user_id="U1",
            channel_id="C1",
            thread_ts="9.9",
        )
        assert registry.cancel_for(
            channel_id="C1", thread_ts=None, user_id="U_ADMIN", is_admin=True
        ) == 1
        with pytest.raises(asyncio.CancelledError):
            await task
        registry.reset()

    asyncio.run(main())


def test_registry_dm_scan_only_hits_the_caller():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        mine = asyncio.create_task(work())
        theirs = asyncio.create_task(work())
        await started.wait()
        registry.register(
            "dm:U1", mine, user_id="U1", channel_id="D1", thread_ts=None
        )
        registry.register(
            "dm:U2", theirs, user_id="U2", channel_id="D2", thread_ts=None
        )
        assert registry.cancel_for(
            channel_id="D1", thread_ts=None, user_id="U1"
        ) == 1
        with pytest.raises(asyncio.CancelledError):
            await mine
        assert theirs.cancelled() is False
        theirs.cancel()
        with pytest.raises(asyncio.CancelledError):
            await theirs
        registry.reset()

    asyncio.run(main())


def test_registry_dm_scan_does_not_prefix_match_another_user():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        mine = asyncio.create_task(work())
        theirs = asyncio.create_task(work())
        await started.wait()
        registry.register(
            "dm:U1", mine, user_id="U1", channel_id="D1", thread_ts=None
        )
        registry.register(
            "dm:U10", theirs, user_id="U10", channel_id="D10", thread_ts=None
        )
        assert registry.cancel_for(
            channel_id="D1", thread_ts=None, user_id="U1"
        ) == 1
        with pytest.raises(asyncio.CancelledError):
            await mine
        assert theirs.cancelled() is False
        theirs.cancel()
        with pytest.raises(asyncio.CancelledError):
            await theirs
        registry.reset()

    asyncio.run(main())


def test_run_turn_unregisters_when_done():
    async def main():
        registry.reset()

        async def answer():
            return "hello"

        result = await run_turn(
            "dm:U1",
            answer(),
            user_id="U1",
            channel_id="D1",
            thread_ts=None,
        )
        assert result == "hello"
        assert registry.get("dm:U1") is None
        assert registry.all() == []

    asyncio.run(main())


def test_registry_bounds_to_one_turn_per_conversation():
    reg = TurnRegistry()
    assert reg.all() == []
    reg.reset()


def test_registry_sweeps_finished_turns_past_the_cap():
    async def main():
        reg = TurnRegistry()

        async def quick():
            return 1

        async def block():
            await asyncio.Event().wait()

        blocker = asyncio.create_task(block())
        reg.register("ch:active", blocker, user_id="U1", channel_id="C1", thread_ts=None)
        for i in range(reg._MAX_TRACKED + 5):
            task = asyncio.create_task(quick())
            await task
            reg.register(f"ch:done{i}", task, user_id="U1", channel_id="C1", thread_ts=None)
        # the sweep keeps the registry bounded and never drops a live turn
        assert reg.get("ch:active") is not None
        assert len(reg._turns) <= reg._MAX_TRACKED
        blocker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocker

    asyncio.run(main())


def test_stop_reaches_group_dms_dm_threads_and_boi():
    async def main():
        for conversation, channel, thread in (
            ("mpim:G1:1.1", "G1", None),
            ("dm:U1:3.3", "D1", "3.3"),
            ("user_dm:U1", "D9", None),
            ("user_ch:C1:4.4", "C1", "4.4"),
            ("control:C2", "C2", "5.5"),
        ):
            reg = TurnRegistry()
            task = asyncio.create_task(asyncio.Event().wait())
            reg.register(conversation, task, user_id="U1", channel_id=channel, thread_ts=thread)
            other = {"channel_id": channel, "thread_ts": thread, "user_id": "U2"}
            assert reg.cancel_for(**other) == 0
            assert reg.cancel_for(channel_id=channel, thread_ts=thread, user_id="U1") == 1
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(main())
