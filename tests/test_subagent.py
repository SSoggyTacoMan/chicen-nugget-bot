import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.ai.subagent import _action_allowed, run_subagent
from bot.ai.tools import Toolbox, ToolContext


def _ctx(**overrides):
    values = dict(
        db=MagicMock(),
        settings=MagicMock(),
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
    )
    values.update(overrides)
    return ToolContext(**values)


def _response(content="", calls=None):
    tool_calls = []
    for index, (name, args) in enumerate(calls or []):
        tool_calls.append(
            SimpleNamespace(
                id=f"call_{index}",
                function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )
        )
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeAgent:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def _chat(self, messages, **kwargs):
        self.calls.append((list(messages), dict(kwargs)))
        return self.responses.pop(0), "primary"


class FakeToolbox:
    def __init__(self):
        self.calls = []

    async def execute(self, name, args, ctx):
        self.calls.append((name, args, ctx))
        return "tool result"


def test_sandbox_action_guard():
    assert _action_allowed("sandbox", {"action": "read"})
    assert _action_allowed("sandbox", {"action": "search"})
    assert _action_allowed("sandbox", {})
    assert not _action_allowed("sandbox", {"action": "exec"})
    assert not _action_allowed("sandbox", {"action": "delete"})
    assert _action_allowed("search_web", {})


def test_subagent_uses_only_its_allowlist():
    async def main():
        agent = FakeAgent(
            [
                _response(calls=[("search_web", {"query": "thing"})]),
                _response("the brief"),
            ]
        )
        toolbox = FakeToolbox()
        brief = await run_subagent(
            agent, toolbox, kind="research", task="find thing", ctx=_ctx()
        )
        assert brief == "the brief"
        assert toolbox.calls[0][0] == "search_web"
        assert toolbox.calls[0][2].delegate_depth == 1
        first_tools = agent.calls[0][1]["allowed_tools"]
        assert "search_web" in first_tools
        assert "github_write" not in first_tools
        assert agent.calls[1][1]["tools"] is True

    asyncio.run(main())


def test_subagent_refuses_a_write_tool():
    async def main():
        agent = FakeAgent(
            [
                _response(calls=[("github_write", {"action": "merge"})]),
                _response("could not inspect"),
            ]
        )
        toolbox = FakeToolbox()
        brief = await run_subagent(
            agent, toolbox, kind="research", task="merge a pr", ctx=_ctx()
        )
        assert brief == "could not inspect"
        assert toolbox.calls == []
        tool_message = agent.calls[1][0][-1]
        assert "not available" in tool_message["content"]

    asyncio.run(main())


def test_subagent_refuses_recursion():
    async def main():
        agent = FakeAgent([])
        brief = await run_subagent(
            agent,
            FakeToolbox(),
            kind="research",
            task="x",
            ctx=_ctx(delegate_depth=1),
        )
        assert "cannot delegate" in brief
        assert agent.calls == []

    asyncio.run(main())


def test_delegate_tool_refuses_nested_call():
    async def main():
        box = Toolbox(MagicMock())
        result = await box.execute(
            "delegate",
            {"kind": "research", "task": "x"},
            _ctx(delegate_depth=1),
        )
        assert "cannot delegate again" in result

    asyncio.run(main())


def test_definitions_named_only_returns_requested():
    box = Toolbox(MagicMock())
    names = {
        item["function"]["name"]
        for item in box.definitions_named({"search_web", "github_info"})
    }
    assert names == {"search_web", "github_info"}
