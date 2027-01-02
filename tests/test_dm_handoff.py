"""The dm_handoff tool: move DM-only work into a DM or the control channel."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from bot.ai.tools import Toolbox, ToolContext
from bot.runtime import runtime


def _ctx(client=None, **overrides) -> ToolContext:
    db = MagicMock()
    db.kv_get.return_value = None
    defaults = {
        "db": db,
        "settings": MagicMock(),
        "client": client or AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_OWNER",
        "channel_id": "C_GENERAL",
        "thread_ts": None,
        "is_dm": False,
        "is_owner": True,
        "is_admin": False,
        "approval_token": "test",
        "message_ts": "1700.0",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def _patch_posted(ts="1700.5"):
    """Patch slack posting in the tools namespace and the reply poster."""
    post_mock = AsyncMock(return_value={"ts": ts})
    chunks_mock = AsyncMock(return_value=["1700.6"])
    patches = (
        patch("bot.ai.tools.post", post_mock),
        patch("bot.features.agent._post_chunks", chunks_mock),
        patch("bot.features.progress.ProgressReporter", autospec=True),
    )
    return patches, chunks_mock


def test_dm_handoff_denied_for_guests():
    ctx = _ctx(is_owner=False, is_admin=False, approval_token="")

    async def run():
        return await Toolbox(MagicMock()).execute("dm_handoff", {"request": "do it"}, ctx)

    assert "only the owner/admin" in asyncio.run(run())


def test_dm_handoff_refuses_inside_a_dm():
    ctx = _ctx(is_dm=True)
    agent = MagicMock()
    old = runtime.agent
    runtime.agent = agent
    try:

        async def run():
            return await Toolbox(MagicMock())._tool_dm_handoff({"request": "do it"}, ctx)

        result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "already in a private place" in result
    agent.reply.assert_not_called()


def test_dm_handoff_runs_turn_in_dm_thread():
    client = AsyncMock()
    client.conversations_open = AsyncMock(return_value={"channel": {"id": "D_PRIV"}})
    ctx = _ctx(client=client)
    agent = MagicMock()
    agent.reply = AsyncMock(return_value="all done")
    old = runtime.agent
    runtime.agent = agent
    patches, chunks = _patch_posted()
    try:
        with patches[0], patches[1], patches[2]:

            async def run():
                result = await Toolbox(MagicMock())._tool_dm_handoff(
                    {"request": "stack three emoji in the sandbox"}, ctx
                )
                await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))
                return result

            result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "handed off" in result
    # The turn ran as a real DM conversation keyed to the handoff post's thread.
    _, kwargs = agent.reply.call_args
    assert kwargs["conversation"] == "dm:U_OWNER:1700.5"
    assert kwargs["is_dm"] is True
    assert kwargs["trigger"] == "dm"
    assert "stack three emoji" in kwargs["text"]
    # The answer was posted back into the DM thread, not the channel.
    chunks.assert_called_once()
    args, ckwargs = chunks.call_args
    assert args[1] == "D_PRIV"
    assert args[2] == "all done"
    assert ckwargs["thread_ts"] == "1700.5"


def test_dm_handoff_to_control_channel_owner_only():
    ctx = _ctx(is_owner=False, is_admin=True)
    old = runtime.agent
    runtime.agent = MagicMock()
    try:

        async def run():
            return await Toolbox(MagicMock())._tool_dm_handoff(
                {"request": "do it", "target": "control"}, ctx
            )

        result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "only the owner" in result


def test_dm_handoff_control_channel_runs_turn():
    client = AsyncMock()
    ctx = _ctx(client=client)
    ctx.db.kv_get.side_effect = lambda key: (
        "C_PRIV" if key == "config:control_channel_id" else None
    )
    agent = MagicMock()
    agent.reply = AsyncMock(return_value="done here")
    old = runtime.agent
    runtime.agent = agent
    try:
        with (
            patch(
                "bot.boi_delivery.post_as_boi",
                AsyncMock(return_value={"ts": "1700.7"}),
            ),
            patch(
                "bot.features.agent._post_chunks",
                AsyncMock(return_value=["1700.8"]),
            ) as chunks,
            patch("bot.features.progress.ProgressReporter", autospec=True),
        ):

            async def run():
                result = await Toolbox(MagicMock())._tool_dm_handoff(
                    {"request": "deploy the thing", "target": "control"}, ctx
                )
                await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))
                return result

            result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "handed off" in result
    _, kwargs = agent.reply.call_args
    assert kwargs["conversation"] == "control:C_PRIV"
    assert kwargs["channel_id"] == "C_PRIV"
    assert kwargs["is_dm"] is True
    chunks.assert_called_once()
    args, _ = chunks.call_args
    assert args[1] == "C_PRIV"


def test_dm_handoff_control_unconfigured():
    ctx = _ctx()
    agent = MagicMock()
    old = runtime.agent
    runtime.agent = agent
    try:

        async def run():
            return await Toolbox(MagicMock())._tool_dm_handoff(
                {"request": "do it", "target": "control"}, ctx
            )

        result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "no control channel" in result
    agent.reply.assert_not_called()


def test_dm_handoff_turn_failure_posts_error():
    client = AsyncMock()
    client.conversations_open = AsyncMock(return_value={"channel": {"id": "D_PRIV"}})
    ctx = _ctx(client=client)
    agent = MagicMock()
    agent.reply = AsyncMock(side_effect=RuntimeError("model exploded"))
    old = runtime.agent
    runtime.agent = agent
    patches, chunks = _patch_posted()
    try:
        with patches[0], patches[1], patches[2]:

            async def run():
                result = await Toolbox(MagicMock())._tool_dm_handoff({"request": "do it"}, ctx)
                await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))
                return result

            result = asyncio.run(run())
    finally:
        runtime.agent = old
    assert "handed off" in result
    # A failed turn still posts the operator-safe error to the DM thread.
    from bot.ai.turns import TURN_FAILED_OPERATOR

    chunks.assert_called_once_with(client, "D_PRIV", TURN_FAILED_OPERATOR, thread_ts="1700.5")


def test_dm_handoff_enforces_dm_policy(monkeypatch):
    ctx = _ctx(is_owner=False, is_admin=True)
    ctx.settings.dm_ai_allowed.return_value = False
    agent = MagicMock()
    monkeypatch.setattr(runtime, "agent", agent)
    result = asyncio.run(Toolbox(ctx.settings)._tool_dm_handoff({"request": "do it"}, ctx))
    assert "DM AI access is disabled" in result
    ctx.client.conversations_open.assert_not_called()
    agent.reply.assert_not_called()


def test_dm_handoff_propagates_cancellation(monkeypatch):
    client = AsyncMock()
    client.conversations_open.return_value = {"channel": {"id": "D_PRIV"}}
    ctx = _ctx(client=client)
    monkeypatch.setattr(runtime, "agent", MagicMock(reply=AsyncMock(side_effect=asyncio.CancelledError)))
    patches, chunks = _patch_posted()
    with patches[0] as posted, patches[1], patches[2] as reporter:
        async def run():
            await Toolbox(ctx.settings)._tool_dm_handoff({"request": "do it"}, ctx)
            # Only the handoff task: a garbage-collected openai client from an
            # earlier test can add its own cleanup task to this loop.
            outcomes = await asyncio.gather(
                *(task for task in asyncio.all_tasks() if task.get_coro().__name__ == "_run"),
                return_exceptions=True,
            )
            assert len(outcomes) == 1
            assert isinstance(outcomes[0], asyncio.CancelledError)

        asyncio.run(run())
    posted.assert_awaited_with(client, "D_PRIV", "_stopped._", thread_ts="1700.5")
    reporter.return_value.finish.assert_awaited_once()
    chunks.assert_not_called()


def test_dm_handoff_preserves_request_and_legacy_conversation(monkeypatch):
    client = AsyncMock()
    client.conversations_open.return_value = {"channel": {"id": "D_PRIV"}}
    ctx = _ctx(client=client)
    ctx.settings.dm_chats = False
    agent = MagicMock(reply=AsyncMock(return_value="done"))
    monkeypatch.setattr(runtime, "agent", agent)
    request = "alpha  beta\n    indented code"
    patches, _ = _patch_posted()
    with patches[0] as posted, patches[1], patches[2]:
        async def run():
            result = await Toolbox(ctx.settings)._tool_dm_handoff({"request": request}, ctx)
            await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))
            return result

        assert "handed off" in asyncio.run(run())
    kwargs = agent.reply.call_args.kwargs
    assert kwargs["conversation"] == "dm:U_OWNER"
    assert kwargs["text"].endswith(request)
    assert ">alpha  beta\n>    indented code" in posted.call_args.args[2]
