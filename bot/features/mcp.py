"""Owner-managed MCP servers and their tools."""

from __future__ import annotations

import json
import logging
from typing import Any

from bot.ai import mcp
from bot.runtime import runtime
from bot.slack_api import post_ephemeral
from bot.utils.text import escape_mrkdwn, inline_code, redact_error

logger = logging.getLogger(__name__)


def token_key(server_id: int) -> str:
    return f"config:mcp_token:{server_id}"


def server_token(db: Any, server: dict[str, Any]) -> str:
    return str(db.kv_get(token_key(int(server["id"]))) or "")


def _tools(server: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(server.get("tools_json") or "[]")
    except (TypeError, ValueError):
        return []
    return [tool for tool in parsed if isinstance(tool, dict)] if isinstance(parsed, list) else []


async def refresh_server(db: Any, server: dict[str, Any]) -> tuple[bool, str]:
    try:
        mcp.validate_url(str(server.get("url") or ""))
        await mcp.check_host(str(server.get("url") or ""))
        tools = await mcp.list_tools(str(server["url"]), server_token(db, server))
    except Exception as exc:  # noqa: BLE001 - store the error, don't crash
        message = str(exc) or exc.__class__.__name__
        db.set_mcp_error(int(server["id"]), message)
        return False, message
    db.set_mcp_tools(int(server["id"]), tools)
    return True, f"{len(tools)} tools"


async def cmd_mcp(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    db = runtime.db
    if user_id != settings.owner_user_id:
        await post_ephemeral(
            client, channel_id, user_id, "only the owner can manage MCP servers."
        )
        return
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = (action or "list").lower()
    parts = rest.split()
    name = mcp.normalize_name(parts[0]) if parts else ""

    if action in {"list", "status", ""}:
        rows = db.mcp_servers()
        if not rows:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "no MCP servers yet. add one with `/nugget mcp add <name> <https-url> [token]`.",
            )
            return
        lines = ["*MCP servers*"]
        for row in rows:
            state = "on" if row.get("enabled") else "off"
            error = row.get("last_error") or ""
            lines.append(
                f"• `{inline_code(str(row['name']))}` · {state} · {escape_mrkdwn(str(row['url']))} · "
                f"{len(_tools(row))} tools"
                + (f" · error: {escape_mrkdwn(error[:120])}" if error else "")
            )
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return

    if action == "add":
        if len(parts) < 2:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "use `/nugget mcp add <name> <https-url> [token]`. run it in a DM if you pass a token.",
            )
            return
        name = mcp.normalize_name(parts[0])
        if not name:
            await post_ephemeral(client, channel_id, user_id, "use a short lowercase name.")
            return
        if len(parts) > 2 and not channel_id.startswith("D"):
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "run that in a DM so the token does not land in a channel.",
            )
            return
        try:
            url = mcp.validate_url(parts[1])
            await mcp.check_host(url)
        except mcp.MCPError as exc:
            await post_ephemeral(client, channel_id, user_id, str(exc))
            return
        if db.mcp_server(name) is not None:
            await post_ephemeral(
                client, channel_id, user_id, f"`{inline_code(name)}` already exists. remove it first."
            )
            return
        try:
            server_id = db.add_mcp_server(name, url, created_by=user_id)
        except Exception as exc:  # noqa: BLE001
            await post_ephemeral(
                client, channel_id, user_id, f"could not add it: {escape_mrkdwn(redact_error(str(exc)))}"
            )
            return
        if len(parts) > 2:
            db.kv_set(token_key(server_id), parts[2])
        server = db.mcp_server_by_id(server_id) or {}
        ok, message = await refresh_server(db, server)
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            f"added `{inline_code(name)}`. " + (f"loaded {escape_mrkdwn(message)}." if ok else f"could not load tools: {escape_mrkdwn(message)}"),
        )
        return

    if not name:
        await post_ephemeral(
            client, channel_id, user_id, "name a server, e.g. `/nugget mcp refresh github`."
        )
        return
    if action == "refresh" and name == "all":
        rows = db.mcp_servers()
        lines = ["*MCP refresh*"]
        for row in rows:
            ok, message = await refresh_server(db, row)
            lines.append(f"• `{inline_code(str(row['name']))}`: " + (escape_mrkdwn(message) if ok else f"failed: {escape_mrkdwn(message)}"))
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return
    server = db.mcp_server(name)
    if server is None:
        await post_ephemeral(client, channel_id, user_id, f"no MCP server `{inline_code(name)}`.")
        return

    if action in {"enable", "disable"}:
        db.set_mcp_enabled(name, action == "enable")
        await post_ephemeral(client, channel_id, user_id, f"`{inline_code(name)}` is {action}d.")
        return

    if action in {"remove", "delete"}:
        db.kv_del(token_key(int(server["id"])))
        db.delete_mcp_server(name)
        await post_ephemeral(client, channel_id, user_id, f"removed `{inline_code(name)}`.")
        return

    if action == "token":
        if not channel_id.startswith("D"):
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "run that in a DM so the token does not land in a channel.",
            )
            return
        if len(parts) < 2:
            await post_ephemeral(
                client, channel_id, user_id, "use `/nugget mcp token <name> <token>` in a DM."
            )
            return
        db.kv_set(token_key(int(server["id"])), parts[1])
        ok, message = await refresh_server(db, server)
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            "token stored. " + (f"loaded {message}." if ok else f"could not load tools: {message}"),
        )
        return

    if action in {"tools", "show"}:
        tools = _tools(server)
        if not tools:
            await post_ephemeral(
                client, channel_id, user_id, f"`{inline_code(name)}` has no cached tools. try `refresh`."
            )
            return
        lines = [f"*{name} tools*"]
        for tool in tools[:40]:
            read_only = "read" if mcp.tool_is_read_only(tool) else "write"
            lines.append(
                f"• `{inline_code(str(tool.get('name') or ''))}` · {read_only} · "
                f"{escape_mrkdwn(str(tool.get('description') or '')[:120])}"
            )
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return

    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "mcp commands: `list`, `add <name> <url> [token]`, `token <name> <token>`, "
        "`refresh <name|all>`, `enable|disable <name>`, `tools <name>`, `remove <name>`.",
    )


__all__ = [
    "cmd_mcp",
    "refresh_server",
    "server_token",
    "token_key",
]
