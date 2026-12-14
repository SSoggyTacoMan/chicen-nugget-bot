import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from bot.ai import mcp


class FakeResponse:
    def __init__(self, status=200, chunks=None, headers=None):
        self.status_code = status
        self.chunks = chunks or []
        self.headers = headers or {}

    async def aiter_bytes(self):
        for chunk in self.chunks:
            yield chunk


class FakeStream:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        return False


class FakeHttp:
    response = FakeResponse()
    last_request = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url, json=None, headers=None):
        FakeHttp.last_request = {
            "method": method,
            "url": url,
            "json": json,
            "headers": headers,
        }
        return FakeStream(FakeHttp.response)


def _headers(content_type="application/json", session="sid-2"):
    return {"content-type": content_type, "mcp-session-id": session}


def test_post_sends_jsonrpc_headers_and_extracts_the_result(monkeypatch):
    monkeypatch.setattr(mcp.httpx, "AsyncClient", FakeHttp)
    body = json.dumps({"jsonrpc": "2.0", "result": {"ok": True}}).encode()
    FakeHttp.response = FakeResponse(chunks=[body], headers=_headers())

    result, session = asyncio.run(
        mcp._post(
            "https://example.com/mcp",
            "token",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            session="sid-1",
        )
    )
    assert result == {"ok": True}
    assert session == "sid-2"
    request = FakeHttp.last_request
    assert request["method"] == "POST"
    assert request["headers"]["Authorization"] == "Bearer token"
    assert request["headers"]["Mcp-Session-Id"] == "sid-1"
    assert request["headers"]["MCP-Protocol-Version"] == mcp.PROTOCOL_VERSION
    assert request["json"]["method"] == "ping"


def test_post_handles_notifications_and_http_errors(monkeypatch):
    monkeypatch.setattr(mcp.httpx, "AsyncClient", FakeHttp)

    FakeHttp.response = FakeResponse(status=202, headers=_headers(session="new"))
    result, session = asyncio.run(
        mcp._post(
            "https://example.com/mcp",
            "",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            notification=True,
        )
    )
    assert result == {}
    assert session == "new"
    assert "Authorization" not in FakeHttp.last_request["headers"]

    FakeHttp.response = FakeResponse(status=404)
    with pytest.raises(mcp.MCPSessionError):
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))

    FakeHttp.response = FakeResponse(status=410)
    with pytest.raises(mcp.MCPSessionError):
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))

    FakeHttp.response = FakeResponse(status=500)
    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))
    assert "HTTP 500" in str(exc.value)


def test_post_rejects_error_payloads_invalid_json_and_large_bodies(monkeypatch):
    monkeypatch.setattr(mcp.httpx, "AsyncClient", FakeHttp)

    FakeHttp.response = FakeResponse(
        chunks=[json.dumps({"error": {"message": "bad tool"}}).encode()],
        headers=_headers(),
    )
    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))
    assert "bad tool" in str(exc.value)

    FakeHttp.response = FakeResponse(chunks=[b"not json"], headers=_headers())
    with pytest.raises(mcp.MCPError):
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))

    FakeHttp.response = FakeResponse(
        chunks=[b"x" * (mcp.MAX_BODY + 1)], headers=_headers()
    )
    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))
    assert "too large" in str(exc.value)


def test_post_wraps_network_errors(monkeypatch):
    class BrokenHttp(FakeHttp):
        def stream(self, *args, **kwargs):
            raise mcp.httpx.ConnectError("offline")

    monkeypatch.setattr(mcp.httpx, "AsyncClient", BrokenHttp)
    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(mcp._post("https://example.com/mcp", "", {}))
    assert "could not reach" in str(exc.value)


def test_post_network_error_never_leaks_the_url(monkeypatch):
    # hosted MCP urls can carry a token in the query string; the httpx error
    # text embeds the full request URL, so the raised error must not include it
    class BrokenHttp(FakeHttp):
        def stream(self, *args, **kwargs):
            raise mcp.httpx.ConnectError(
                "connect failed: https://example.com/mcp?access_token=SECRET123"
            )

    monkeypatch.setattr(mcp.httpx, "AsyncClient", BrokenHttp)
    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(mcp._post("https://example.com/mcp?access_token=SECRET123", "", {}))
    assert "SECRET123" not in str(exc.value)
    assert "example.com" not in str(exc.value)


def test_parse_body_supports_json_and_event_streams():
    assert mcp._parse_body("", "application/json") == {}
    assert mcp._parse_body('{"result": 1}', "application/json") == {"result": 1}
    stream = (
        'event: message\ndata: {"result": {"first": true}}\n\n'
        'data: {"result": {"second": true}}\n\n'
        "data: [DONE]\n"
    )
    assert mcp._parse_body(stream, "text/event-stream") == {
        "result": {"second": True}
    }
    with pytest.raises(mcp.MCPError):
        mcp._parse_body("data: not-json\n", "text/event-stream")

    with pytest.raises(mcp.MCPError):
        mcp._parse_body("event: message\n", "text/event-stream")
    with pytest.raises(mcp.MCPError):
        mcp._parse_body("[1, 2]", "application/json")


def test_initialize_remembers_the_session_and_tolerates_notification_failure(
    monkeypatch,
):
    calls = []

    async def fake_post(url, token, payload, **kwargs):
        calls.append((url, payload, kwargs))
        if payload.get("method") == "initialize":
            return {"protocolVersion": "2099-01-01"}, "session-1"
        raise mcp.MCPError("notification unsupported")

    monkeypatch.setattr(mcp, "_post", fake_post)
    mcp._sessions.clear()
    version = asyncio.run(mcp.initialize("https://example.com/mcp", "token"))
    assert version == "2099-01-01"
    assert mcp._session_for("https://example.com/mcp") == "session-1"
    assert calls[0][1]["params"]["clientInfo"]["name"] == "chicen-nugget"
    assert calls[1][2]["notification"] is True


def test_list_tools_reinitializes_once_after_a_session_error(monkeypatch):
    responses = [
        mcp.MCPSessionError("expired"),
        ({"tools": [{"name": "a"}, "not-a-tool"]}, "session-2"),
    ]

    async def fake_post(*args, **kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    initialize = AsyncMock()
    monkeypatch.setattr(mcp, "_post", fake_post)
    monkeypatch.setattr(mcp, "initialize", initialize)
    mcp._sessions["https://example.com/mcp"] = "stale"

    tools = asyncio.run(mcp.list_tools("https://example.com/mcp", "token"))
    assert tools == [{"name": "a"}]
    initialize.assert_awaited_once()
    assert mcp._session_for("https://example.com/mcp") == "session-2"


def test_call_tool_never_retries_a_mutating_session_error(monkeypatch):
    async def expired(*args, **kwargs):
        raise mcp.MCPSessionError("expired")

    monkeypatch.setattr(mcp, "_post", expired)
    initialize = AsyncMock()
    monkeypatch.setattr(mcp, "initialize", initialize)
    mcp._sessions["https://example.com/mcp"] = "stale"

    with pytest.raises(mcp.MCPError) as exc:
        asyncio.run(
            mcp.call_tool(
                "https://example.com/mcp", "token", "delete", {}, read_only=False
            )
        )
    assert "did not retry" in str(exc.value)
    initialize.assert_not_awaited()
    assert "https://example.com/mcp" not in mcp._sessions


def test_call_tool_retries_a_read_only_session_error(monkeypatch):
    responses = [
        mcp.MCPSessionError("expired"),
        ({"content": [{"type": "text", "text": "ok"}]}, "session-2"),
    ]

    async def fake_post(*args, **kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(mcp, "_post", fake_post)
    initialize = AsyncMock()
    monkeypatch.setattr(mcp, "initialize", initialize)
    text = asyncio.run(
        mcp.call_tool(
            "https://example.com/mcp", "token", "search", {}, read_only=True
        )
    )
    assert text == "ok"
    initialize.assert_awaited_once()


def test_tool_text_handles_content_types_and_errors():
    assert mcp._tool_text({"content": "plain"}) == "plain"
    assert (
        mcp._tool_text(
            {
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "image"},
                    {"type": "resource", "resource": {"uri": "file://x"}},
                    {"type": "other", "value": 1},
                ]
            }
        )
        == 'hello\n[image]\nfile://x\n{\'type\': \'other\', \'value\': 1}'
    )
    assert mcp._tool_text({"structuredContent": {"a": 1}}) == '{"a": 1}'
    assert mcp._tool_text({"isError": True, "content": "bad"}) == "error: bad"
    assert mcp._tool_text({}) == "(the MCP tool returned no text)"


def test_check_host_rejects_private_resolutions(monkeypatch):
    async def private(host):
        return host == "internal.example"

    monkeypatch.setattr(mcp, "is_private_host", private)
    asyncio.run(mcp.check_host("https://public.example/mcp"))
    with pytest.raises(mcp.MCPError):
        asyncio.run(mcp.check_host("https://internal.example/mcp"))
