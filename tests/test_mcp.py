import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.ai import mcp
from bot.ai.tools import Toolbox, ToolContext
from bot.db import Database
from bot.features import mcp as mcp_feature
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "mcp.db"))
    db.init()
    return db


def _ctx(db, **overrides):
    values = dict(
        db=db,
        settings=MagicMock(),
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
    )
    values.update(overrides)
    return ToolContext(**values)


def _tools():
    return [
        {
            "name": "search",
            "description": "search things",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {"type": "object"},
        },
        {
            "name": "delete",
            "description": "delete things",
            "annotations": {"readOnlyHint": False},
            "inputSchema": {"type": "object"},
        },
    ]


def test_mcp_name_url_and_parsing():
    assert mcp.normalize_name("My Server") == "my-server"
    assert mcp.normalize_name("bad!") == ""
    assert mcp.validate_url("https://example.com/mcp") == "https://example.com/mcp"
    for bad in ("http://example.com/mcp", "ftp://example.com", "https://user:pass@example.com"):
        try:
            mcp.validate_url(bad)
            assert False, bad
        except mcp.MCPError:
            pass
    assert mcp._parse_body('data: {"jsonrpc":"2.0","result":{"ok":true}}\n', "text/event-stream")["result"]["ok"] is True
    assert mcp._parse_body('{"result":{"ok":1}}', "application/json")["result"]["ok"] == 1
    assert mcp.tool_is_read_only(_tools()[0]) is True
    assert mcp.tool_is_read_only(_tools()[1]) is False


def test_mcp_does_not_retry_a_mutating_call_after_a_session_error():
    async def run():
        with patch.object(
            mcp, "_post", new=AsyncMock(side_effect=mcp.MCPSessionError("expired"))
        ), patch.object(mcp, "initialize", new=AsyncMock()) as initialize:
            with pytest.raises(mcp.MCPError):
                await mcp.call_tool(
                    "https://example.com/mcp",
                    "token",
                    "delete",
                    {},
                    read_only=False,
                )
            initialize.assert_not_called()

    asyncio.run(run())


def test_mcp_db_stores_encrypted_token(tmp_path):
    db = _db(tmp_path)
    server_id = db.add_mcp_server("demo", "https://example.com/mcp", created_by="U1")
    db.kv_set(mcp_feature.token_key(server_id), "secret-token")
    row = db.mcp_server("demo")
    assert row["url"] == "https://example.com/mcp"
    assert mcp_feature.server_token(db, row) == "secret-token"
    raw = db._one("SELECT value FROM kv WHERE key = ?", (mcp_feature.token_key(server_id),))
    assert raw["value"].startswith("enc:v1:")
    assert db.enabled_mcp_servers()[0]["name"] == "demo"
    assert db.delete_mcp_server("demo") is True


def test_mcp_command_add_list_remove(tmp_path):
    async def main():
        db = _db(tmp_path)
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            old_check = mcp_feature.mcp.check_host
            old_list = mcp_feature.mcp.list_tools
            mcp_feature.mcp.check_host = AsyncMock()
            mcp_feature.mcp.list_tools = AsyncMock(return_value=_tools())
            try:
                client = AsyncMock()
                await mcp_feature.cmd_mcp(
                    AsyncMock(),
                    {
                        "user_id": "U_OWNER",
                        "channel_id": "D1",
                        "text": "add demo https://example.com/mcp token-123",
                    },
                    client,
                )
                row = db.mcp_server("demo")
                assert row is not None
                assert mcp_feature.server_token(db, row) == "token-123"
                assert len(json.loads(row["tools_json"])) == 2
                assert "added `demo`" in client.chat_postEphemeral.await_args.kwargs["text"]

                client.reset_mock()
                await mcp_feature.cmd_mcp(
                    AsyncMock(),
                    {"user_id": "U_OWNER", "channel_id": "D1", "text": "list"},
                    client,
                )
                assert "demo" in client.chat_postEphemeral.await_args.kwargs["text"]

                client.reset_mock()
                await mcp_feature.cmd_mcp(
                    AsyncMock(),
                    {"user_id": "U_OWNER", "channel_id": "D1", "text": "remove demo"},
                    client,
                )
                assert db.mcp_server("demo") is None
            finally:
                mcp_feature.mcp.check_host = old_check
                mcp_feature.mcp.list_tools = old_list
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_mcp_token_is_rejected_in_a_channel(tmp_path):
    async def main():
        db = _db(tmp_path)
        settings = MagicMock()
        settings.owner_user_id = "U_OWNER"
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await mcp_feature.cmd_mcp(
                AsyncMock(),
                {
                    "user_id": "U_OWNER",
                    "channel_id": "C1",
                    "text": "add demo https://example.com/mcp secret",
                },
                client,
            )
            assert db.mcp_server("demo") is None
            assert "DM" in client.chat_postEphemeral.await_args.kwargs["text"]
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_mcp_tools_and_approval(tmp_path):
    async def main():
        db = _db(tmp_path)
        server_id = db.add_mcp_server("demo", "https://example.com/mcp")
        db.kv_set(mcp_feature.token_key(server_id), "token")
        db.set_mcp_tools(server_id, _tools())
        box = Toolbox(MagicMock(), db=db)
        ctx = _ctx(db)
        ctx.client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.9"})

        listed = json.loads(await box.execute("mcp_list", {}, ctx))
        assert listed[0]["tools"][0]["name"] == "search"
        assert listed[0]["tools"][0]["read_only"] is True

        old_call = mcp.call_tool
        mcp.call_tool = AsyncMock(return_value="tool output")
        try:
            read = await box.execute(
                "mcp_call",
                {"server": "demo", "tool": "search", "arguments": {"q": "x"}},
                ctx,
            )
            assert read == "tool output"
            mcp.call_tool.assert_awaited_once()

            denied = json.loads(
                await box.execute(
                    "mcp_call",
                    {"server": "demo", "tool": "delete", "arguments": {}},
                    ctx,
                )
            )
            assert denied["pending_approval"] is True
        finally:
            mcp.call_tool = old_call

    asyncio.run(main())


def test_mcp_approval_reason():
    from bot.features.approvals import approval_reason

    db = MagicMock()
    db.mcp_server.return_value = {"tools_json": json.dumps(_tools())}
    ctx = SimpleNamespace(db=db)
    assert approval_reason("mcp_call", {"server": "demo", "tool": "search"}, ctx) is None
    assert approval_reason("mcp_call", {"server": "demo", "tool": "delete"}, ctx) == "call a mutating MCP tool"
    assert approval_reason("mcp_call", {"server": "nope", "tool": "x"}, ctx) == "call an MCP tool"
