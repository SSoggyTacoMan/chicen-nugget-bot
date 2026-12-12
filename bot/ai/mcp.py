"""A small MCP client over Streamable HTTP.

Only what chicen needs: initialize, tools/list and tools/call. Servers are
owner-managed, HTTPS-only, and every request goes through the same private-host
guard as the rest of the bot. Tokens live in the encrypted kv store, never in
the server row.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.slack_api import is_private_host, public_http

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
MAX_BODY = 1_000_000
MAX_TEXT = 7000
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")

_sessions: dict[str, str] = {}
_next_id = 0


class MCPError(RuntimeError):
    """An MCP server failed in a way worth showing to the owner."""


class MCPSessionError(MCPError):
    """The server forgot or rejected the session, so one reinitialize is safe."""


def normalize_name(raw: str) -> str:
    name = (raw or "").strip().lower().replace(" ", "-")
    return name if _NAME.match(name) else ""


def validate_url(raw: str) -> str:
    url = (raw or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise MCPError("MCP servers must use https.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise MCPError("that URL is not a plain https endpoint.")
    return url


def _parse_body(text: str, content_type: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}
    if "text/event-stream" in (content_type or "") or raw.startswith(("event:", "data:")):
        payloads = [
            line[5:].strip()
            for line in raw.splitlines()
            if line.startswith("data:")
        ]
        for payload in reversed(payloads):
            if not payload or payload == "[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
        raise MCPError("the MCP server returned an event stream without JSON.")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise MCPError("the MCP server returned something that is not JSON.") from exc
    if not isinstance(parsed, dict):
        raise MCPError("the MCP server returned an unexpected JSON shape.")
    return parsed


def _session_for(url: str) -> str:
    return _sessions.get(url, "")


_SESSIONS_MAX = 64


def _remember_session(url: str, session: str | None) -> None:
    if session:
        _sessions[url] = session
        if len(_sessions) > _SESSIONS_MAX:
            # evict the oldest entries; live sessions re-register on next call
            for stale in list(_sessions)[: len(_sessions) - _SESSIONS_MAX]:
                _sessions.pop(stale, None)


async def _post(
    url: str,
    token: str,
    payload: dict[str, Any],
    *,
    session: str = "",
    notification: bool = False,
) -> tuple[dict[str, Any], str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["Mcp-Session-Id"] = session
    try:
        async with public_http(
            timeout=25,
            follow_redirects=False,
        ) as http:
            async with http.stream("POST", url, json=payload, headers=headers) as response:
                status = response.status_code
                response_headers = response.headers
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        raise MCPError("the MCP response is too large.")
    except MCPError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        # httpx error text embeds the request URL, which may carry a token in
        # its query string for some hosted MCP servers; never surface it in
        # the error or the logs.
        logger.warning("MCP request to host %s failed: %s", urlparse(url).hostname or "?", type(exc).__name__)
        raise MCPError("could not reach the MCP server.") from exc
    if status in {404, 410}:
        raise MCPSessionError(
            f"the MCP session expired (HTTP {status}); reinitializing."
        )
    if status >= 400:
        raise MCPError(f"the MCP server returned HTTP {status}.")
    if notification:
        return {}, response_headers.get("mcp-session-id", session)
    data = _parse_body(
        body.decode("utf-8", errors="replace"),
        response_headers.get("content-type", ""),
    )
    if data.get("error"):
        error = data["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise MCPError(f"MCP error: {message}")
    result = data.get("result")
    return (result if isinstance(result, dict) else {}), response_headers.get(
        "mcp-session-id", session
    )


async def initialize(url: str, token: str) -> str:
    global _next_id
    _next_id += 1
    result, session = await _post(
        url,
        token,
        {
            "jsonrpc": "2.0",
            "id": _next_id,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "chicen-nugget", "version": "1"},
            },
        },
    )
    _remember_session(url, session)
    try:
        await _post(
            url,
            token,
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            session=session,
            notification=True,
        )
    except MCPError:
        # Plenty of stateless servers do not implement the notification.
        logger.debug("MCP initialized without the notification", exc_info=True)
    return str(result.get("protocolVersion") or PROTOCOL_VERSION)


async def list_tools(url: str, token: str) -> list[dict[str, Any]]:
    global _next_id
    _next_id += 1
    try:
        result, session = await _post(
            url,
            token,
            {"jsonrpc": "2.0", "id": _next_id, "method": "tools/list", "params": {}},
            session=_session_for(url),
        )
    except MCPSessionError:
        # A stale session should cost one reinitialize, not a broken server.
        _sessions.pop(url, None)
        await initialize(url, token)
        _next_id += 1
        result, session = await _post(
            url,
            token,
            {"jsonrpc": "2.0", "id": _next_id, "method": "tools/list", "params": {}},
            session=_session_for(url),
        )
    _remember_session(url, session)
    tools = result.get("tools")
    return [tool for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []


def _tool_text(result: dict[str, Any]) -> str:
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, str):
        parts.append(content)
    for item in content or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text") or ""))
        elif kind == "image":
            parts.append("[image]")
        elif kind == "resource":
            resource = item.get("resource") or {}
            parts.append(str(resource.get("uri") or resource.get("text") or "[resource]"))
        else:
            parts.append(str(item))
    if not parts and result.get("structuredContent") is not None:
        try:
            parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
        except (TypeError, ValueError):
            parts.append(str(result["structuredContent"]))
    text = "\n".join(part for part in parts if part).strip()
    if result.get("isError") and text:
        return f"error: {text}"
    return text or "(the MCP tool returned no text)"


async def call_tool(
    url: str,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    read_only: bool = False,
) -> str:
    global _next_id
    _next_id += 1
    try:
        result, session = await _post(
            url,
            token,
            {
                "jsonrpc": "2.0",
                "id": _next_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {}},
            },
            session=_session_for(url),
        )
    except MCPSessionError as exc:
        # A session error means the server may have already run the call. Never
        # retry a mutating tool: a duplicate write is worse than a failed one.
        _sessions.pop(url, None)
        if not read_only:
            raise MCPError(
                "the MCP session expired while calling a mutating tool. "
                "it may have run, so i did not retry it; check the server and try again."
            ) from exc
        await initialize(url, token)
        _next_id += 1
        result, session = await _post(
            url,
            token,
            {
                "jsonrpc": "2.0",
                "id": _next_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {}},
            },
            session=_session_for(url),
        )
    _remember_session(url, session)
    return _tool_text(result)[:MAX_TEXT]


def tool_is_read_only(tool: dict[str, Any]) -> bool:
    annotations = tool.get("annotations")
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
        return True
    return False


async def check_host(url: str) -> None:
    host = urlparse(url).hostname or ""
    if await is_private_host(host):
        raise MCPError("that MCP host resolves to a private or reserved address.")


__all__ = [
    "MCPError",
    "MCPSessionError",
    "call_tool",
    "check_host",
    "initialize",
    "list_tools",
    "normalize_name",
    "tool_is_read_only",
    "validate_url",
]
