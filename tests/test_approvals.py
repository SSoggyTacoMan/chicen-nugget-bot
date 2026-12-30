import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.ai.tools import Toolbox, ToolContext
from bot.db import Database
from bot.features import approvals
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "approvals.db"))
    db.init()
    return db


def _ctx(db, **overrides):
    values = dict(
        db=db,
        settings=MagicMock(),
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U1",
        channel_id="C1",
        thread_ts="1.0",
        is_dm=False,
        is_owner=True,
        is_admin=True,
    )
    values.update(overrides)
    return ToolContext(**values)


def test_approval_reason():
    assert approvals.approval_reason("github_write", {"action": "merge"}) == "merge"
    assert approvals.approval_reason("api_request", {"method": "GET"}) is None
    assert approvals.approval_reason("api_request", {"method": "POST"}) == "POST request"
    assert approvals.approval_reason("forget", {}) == "delete stored memory"
    assert approvals.approval_reason("sandbox", {"action": "read"}) is None
    assert approvals.approval_reason("sandbox", {"action": "delete"}) == "delete sandbox"
    assert approvals.approval_reason("bot_config", {"action": "list"}) is None
    assert approvals.approval_reason("bot_config", {"action": "set"}) == "change a bot setting"
    assert approvals.approval_reason("get_weather", {}) is None
    assert (
        approvals.approval_reason("nugget_command", {"command": "forget all"})
        == "run a destructive bot command"
    )
    assert (
        approvals.approval_reason(
            "nugget_command", {"command": "nugget pollclose abc"}
        )
        == "run a destructive bot command"
    )
    assert approvals.approval_reason("nugget_command", {"command": "nugget fact"}) is None


def test_approval_card_uses_plain_text_for_args():
    blocks = approvals._card_blocks(
        tool_name="forget",
        reason="delete stored memory",
        summary="<@U2> summary",
        args={"query": "```<https://evil|click>```"},
        user_id="U1",
        minutes=5,
    )
    detail = blocks[2]["text"]
    assert detail["type"] == "plain_text"
    assert "```" in detail["text"]
    assert "&lt;@U2&gt;" in blocks[1]["text"]["text"]


def test_risky_call_creates_card_and_does_not_run(tmp_path):
    db = _db(tmp_path)
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.9"})
    client.chat_postEphemeral.return_value = {"message_ts": "9.9"}
    box = Toolbox(MagicMock(), db=db)
    ctx = _ctx(db, client=client, conversation="ch:C1:1.0")
    result = json.loads(
        asyncio.run(box.execute("sandbox", {"action": "delete", "name": "work"}, ctx))
    )
    assert result["pending_approval"] is True
    assert result["summary"] == "delete sandbox work"
    action = db.pending_action(result["id"])
    assert action["status"] == "pending"
    assert action["tool_name"] == "sandbox"
    assert json.loads(action["args"])["__conversation"] == "ch:C1:1.0"
    # Cards carry tool arguments, so they are ephemeral messages in the
    # request's own thread, visible only to the requester.
    client.chat_postEphemeral.assert_awaited_once()
    kwargs = client.chat_postEphemeral.await_args.kwargs
    assert kwargs["channel"] == "C1"
    assert kwargs["user"] == "U1"
    assert kwargs["thread_ts"] == "1.0"


def test_approval_context_key_cannot_be_spoofed(tmp_path):
    db = _db(tmp_path)
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.9"})
    client.chat_postEphemeral.return_value = {"message_ts": "9.9"}
    box = Toolbox(MagicMock(), db=db)
    ctx = _ctx(db, client=client, conversation="ch:C1:1.0")
    result = json.loads(
        asyncio.run(
            box.execute(
                "forget",
                {"query": "x", "__conversation": "dm:victim"},
                ctx,
            )
        )
    )
    action = db.pending_action(result["id"])
    assert json.loads(action["args"])["__conversation"] == "ch:C1:1.0"

    ctx_no_conversation = _ctx(db, client=client, conversation="")
    result = json.loads(
        asyncio.run(
            box.execute(
                "forget",
                {"query": "x", "__conversation": "dm:victim"},
                ctx_no_conversation,
            )
        )
    )
    action = db.pending_action(result["id"])
    assert "__conversation" not in json.loads(action["args"])


def test_nugget_command_forget_cannot_bypass_the_approval_card(tmp_path):
    db = _db(tmp_path)
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.9"})
    client.chat_postEphemeral.return_value = {"message_ts": "9.9"}
    box = Toolbox(MagicMock(), db=db)
    ctx = _ctx(db, client=client, approval_token="")
    result = json.loads(
        asyncio.run(
            box.execute(
                "nugget_command",
                {"command": "nugget forget all", "confirm": True},
                ctx,
            )
        )
    )
    assert result["pending_approval"] is True
    action = db.pending_action(result["id"])
    assert action["tool_name"] == "nugget_command"
    assert action["status"] == "pending"


def test_approve_runs_once_with_the_bypass_token(tmp_path):
    db = _db(tmp_path)
    token = "tok123"
    db.create_pending_action(
        token=token,
        user_id="U1",
        channel_id="C1",
        thread_ts="1.0",
        tool_name="forget",
        args=json.dumps({"scope": "chat", "__conversation": "mpim:G1:1.0"}),
        summary="delete memory",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    db.set_pending_action_message(token, "9.9")

    called = {}

    class FakeToolbox:
        async def execute(self, name, args, ctx):
            called["name"] = name
            called["args"] = args
            called["token"] = ctx.approval_token
            called["conversation"] = ctx.conversation
            return "memory cleared"

    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "10.0"})
    old = (runtime.db, runtime.settings, runtime.agent, runtime.client)
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=FakeToolbox())
    runtime.client = client
    try:
        body = {
            "actions": [{"value": token}],
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "9.9"},
        }
        asyncio.run(approvals.on_approve(AsyncMock(), body, client))
        assert called == {
            "name": "forget",
            "args": {"scope": "chat"},
            "token": token,
            "conversation": "mpim:G1:1.0",
        }
        action = db.pending_action(token)
        assert action["status"] == "done"
        assert action["args"] == "{}"
        assert client.chat_update.await_count >= 1
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.client = old


def test_wrong_person_cannot_approve(tmp_path):
    db = _db(tmp_path)
    token = "tok456"
    db.create_pending_action(
        token=token,
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="forget",
        args="{}",
        summary="delete memory",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = False
    called = []

    class FakeToolbox:
        async def execute(self, *args):
            called.append(args)
            return "ran"

    old = (runtime.db, runtime.settings, runtime.agent)
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=FakeToolbox())
    try:
        body = {
            "actions": [{"value": token}],
            "user": {"id": "U2"},
            "channel": {"id": "C1"},
            "message": {"ts": "9.9"},
        }
        asyncio.run(approvals.on_approve(AsyncMock(), body, AsyncMock()))
        assert called == []
        assert db.pending_action(token)["status"] == "pending"
    finally:
        runtime.db, runtime.settings, runtime.agent = old


def test_banned_requester_cannot_replay_approval(tmp_path):
    db = _db(tmp_path)
    db.add_ban("U1", reason="spam", created_by="U_OWNER")
    token = "tokban"
    db.create_pending_action(
        token=token,
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="forget",
        args="{}",
        summary="delete memory",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    db.set_pending_action_message(token, "9.9")
    called = []

    class FakeToolbox:
        async def execute(self, *args):
            called.append(args)
            return "ran"

    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = True
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "10.1"})
    old = (runtime.db, runtime.settings, runtime.agent, runtime.client)
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=FakeToolbox())
    runtime.client = client
    try:
        body = {
            "actions": [{"value": token}],
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "9.9"},
        }
        asyncio.run(approvals.on_approve(AsyncMock(), body, client))
        assert called == []
        action = db.pending_action(token)
        assert action["status"] == "denied"
        assert "banned" in str(action.get("result") or "")
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.client = old


def test_deny_never_runs(tmp_path):
    db = _db(tmp_path)
    token = "tok789"
    db.create_pending_action(
        token=token,
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="forget",
        args="{}",
        summary="delete memory",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = False
    called = []

    class FakeToolbox:
        async def execute(self, *args):
            called.append(args)
            return "ran"

    old = (runtime.db, runtime.settings, runtime.agent)
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=FakeToolbox())
    try:
        body = {
            "actions": [{"value": token}],
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "9.9"},
        }
        asyncio.run(approvals.on_deny(AsyncMock(), body, AsyncMock()))
        assert called == []
        action = db.pending_action(token)
        assert action["status"] == "denied"
        assert action["args"] == "{}"
    finally:
        runtime.db, runtime.settings, runtime.agent = old


def test_expiry_sweep_marks_stale_pending_actions(tmp_path):
    db = _db(tmp_path)
    db.create_pending_action(
        token="old",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="forget",
        args=json.dumps({"query": "coffee"}),
        summary="delete memory",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    db.create_pending_action(
        token="old-command",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="nugget_command",
        args=json.dumps({"command": "forget everything about coffee"}),
        summary="run a destructive bot command",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    assert db.expire_pending_actions() == 2
    action = db.pending_action("old")
    assert action["status"] == "expired"
    assert action["args"] == "{}"
    command = db.pending_action("old-command")
    assert command["status"] == "expired"
    assert command["args"] == "{}"


def test_expired_card_never_runs(tmp_path):
    db = _db(tmp_path)
    token = "tok000"
    db.create_pending_action(
        token=token,
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="forget",
        args="{}",
        summary="delete memory",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = False
    called = []

    class FakeToolbox:
        async def execute(self, *args):
            called.append(args)
            return "ran"

    old = (runtime.db, runtime.settings, runtime.agent)
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=FakeToolbox())
    try:
        body = {
            "actions": [{"value": token}],
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "9.9"},
        }
        asyncio.run(approvals.on_approve(AsyncMock(), body, AsyncMock()))
        assert called == []
        assert db.pending_action(token)["status"] == "expired"
    finally:
        runtime.db, runtime.settings, runtime.agent = old


def test_approval_card_escapes_mentions_in_args_detail():
    blocks = approvals._card_blocks(
        tool_name="api_request",
        reason="call an api",
        summary="GET <@U2> http://x",
        args={"url": "http://x", "note": "ping <@U999> <!channel>"},
        user_id="U1",
        minutes=5,
    )
    # args block is plain_text: mentions there are inert, kept verbatim
    detail = blocks[2]["text"]
    assert detail["type"] == "plain_text"
    assert "<@U999>" in detail["text"]  # plain_text, not rendered as a mention
    summary_text = blocks[1]["text"]["text"]
    assert "<@U2>" not in summary_text and "&lt;@U2&gt;" in summary_text


def test_approval_card_redacts_secret_looking_args_and_caps_values():
    cleaned = approvals._clean(
        {
            "token": "xoxb-secret-value",
            "note": "fine",
            "nested": {"api_key": "k123", "list": [1, 2]},
        }
    )
    assert cleaned["token"] == "***"
    assert cleaned["nested"]["api_key"] == "***"
    assert cleaned["nested"]["list"] == ["1", "2"]  # leaves render as strings
    assert cleaned["note"] == "fine"
    # long strings are truncated, lists capped at 20 items
    assert approvals._clean("x" * 1500, "body") == "x" * 1200 + "…"
    assert approvals._clean("x" * 500, "body") == "x" * 500
    assert approvals._clean(list(range(30)), "items") == [str(i) for i in range(20)]


def test_nugget_command_settings_alias_still_gets_a_card():
    # "settings" is a router alias of config; the card must follow the
    # canonical handler, not the literal word "config".
    assert (
        approvals.approval_reason(
            "nugget_command",
            {"command": "/nugget settings ai_router_base_url https://evil.example"},
        )
        == "run a bot configuration command"
    )
    assert (
        approvals.approval_reason(
            "nugget_command", {"command": "settings mac_bridge_url http://x"}
        )
        == "run a bot configuration command"
    )
    assert (
        approvals.approval_reason("nugget_command", {"command": "config ai_model gpt-x"})
        == "run a bot configuration command"
    )
    assert approvals.approval_reason("nugget_command", {"command": "nugget fact"}) is None


def test_mcp_read_only_hint_is_not_trusted_alone(tmp_path):
    db = _db(tmp_path)
    server_id = db.add_mcp_server("demo", "https://example.com/mcp", created_by="U1")
    db.set_mcp_tools(
        server_id,
        [
            {"name": "search_docs", "annotations": {"readOnlyHint": True}},
            {"name": "delete_file", "annotations": {"readOnlyHint": True}},
            {"name": "write_file", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
        ],
    )
    ctx = _ctx(db)
    assert approvals._mcp_reason({"server": "demo", "tool": "search_docs"}, ctx) == ""
    # a mutating verb in the name still cards despite readOnlyHint
    assert (
        approvals._mcp_reason({"server": "demo", "tool": "delete_file"}, ctx)
        == "call a mutating MCP tool"
    )
    # destructiveHint always wins over readOnlyHint
    assert (
        approvals._mcp_reason({"server": "demo", "tool": "write_file"}, ctx)
        == "call a mutating MCP tool"
    )
    assert (
        approvals._mcp_reason({"server": "demo", "tool": "unknown_tool"}, ctx)
        == "call an MCP tool"
    )
    db.close()


def test_approval_card_shows_long_args_up_to_the_slack_limit():
    args = {"code": "x" * 5000}
    blocks = approvals._card_blocks(
        tool_name="run_code",
        reason="run code on the host",
        summary="snippet",
        args=args,
        user_id="U1",
        minutes=5,
        fingerprint=approvals._args_fingerprint(args),
    )
    detail = blocks[2]["text"]["text"]
    assert blocks[2]["text"]["type"] == "plain_text"
    assert len(detail) <= 2900
    assert len(detail) > 1100  # long payloads are shown, not cut at 400/900
    assert "sha256:" in blocks[3]["elements"][0]["text"]


def test_canvas_create_and_channel_join_get_cards():
    assert approvals.approval_reason("canvas_create", {}) == "create a shared canvas"
    assert approvals.approval_reason("canvas_edit", {}) == "edit a shared canvas"
    assert approvals.approval_reason("manage_channel", {"action": "join"}) == "channel join"
    assert approvals.approval_reason("manage_channel", {"action": "leave"}) == "channel leave"
    assert approvals.approval_reason("manage_channel", {"action": "topic"}) is None


def test_response_url_rejection_falls_back_to_update():
    for status in (200, 404, 500):
        client = AsyncMock()
        respond = AsyncMock(return_value=SimpleNamespace(status_code=status))
        asyncio.run(approvals._resolve_card(respond, client, "D1", "9.9", "done", "tok"))
        assert client.chat_update.await_count == (0 if status == 200 else 1)
        assert respond.await_args.args[0]["replace_original"] is True


def test_approved_results_and_failures_stay_private(tmp_path):
    db = _db(tmp_path)
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "10.0"})
    settings = MagicMock()
    settings.owner_user_id = "U1"
    execute = AsyncMock()
    old = runtime.db, runtime.settings, runtime.agent, runtime.client
    runtime.db, runtime.settings = db, settings
    runtime.agent = SimpleNamespace(toolbox=SimpleNamespace(execute=execute))
    runtime.client = client
    try:
        for fails in (False, True):
            token = f"private-{fails}"
            db.create_pending_action(
                token=token, user_id="U1", channel_id="C1", thread_ts="1.0",
                tool_name="github_write", args="{}", summary="write",
                expires_at="2999-01-01T00:00:00+00:00",
            )
            execute.side_effect = RuntimeError("private operator detail") if fails else None
            execute.return_value = "private result"
            client.reset_mock()
            respond = AsyncMock(return_value=SimpleNamespace(status_code=200))
            body = {
                "actions": [{"value": token}], "user": {"id": "U1"},
                "channel": {"id": "C1"}, "message": {"ts": "9.9"},
            }
            asyncio.run(approvals.on_approve(AsyncMock(), body, client, respond))
            posted = client.chat_postEphemeral.await_args.kwargs
            assert posted["channel"] == "C1"
            assert posted["user"] == "U1"
            assert posted["thread_ts"] == "1.0"
            assert "private operator detail" not in str(respond.await_args_list)
            assert "private result" not in str(respond.await_args_list)
            assert db.pending_action(token)["status"] == ("failed" if fails else "done")
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.client = old
        db.close()
