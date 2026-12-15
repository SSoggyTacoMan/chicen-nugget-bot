"""Interactive messages spawned from chat by the agent.

Each ``spawn_*`` tool posts a message with buttons in a channel. The button
handlers live here so anyone who clicks gets their own ephemeral reply while
the original message stays usable for everyone else.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from bot.features.welcomer import join_text, leave_text
from bot.runtime import runtime
from bot.slack_api import (
    all_usergroups,
    ensure_usergroup_member,
    ensure_usergroup_not_member,
    post_ephemeral,
)
logger = logging.getLogger(__name__)

GROUP_JOIN_ACTION = "spawn_group_join"
GROUP_LEAVE_ACTION = "spawn_group_leave"


def register(app) -> None:
    app.action(GROUP_JOIN_ACTION)(on_group_join)
    app.action(GROUP_LEAVE_ACTION)(on_group_leave)


# ----------------------------------------------------------- group resolution
def _group_needle(query: str) -> str:
    text = (query or "").strip()
    # Slack renders usergroup mentions as <!subteam^S123|@handle> or
    # <@subteam^S123>; pull out the id, then fall back to @handle/name.
    match = re.search(r"subteam\^([A-Z0-9]+)", text, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    return text.strip("<>").lstrip("@").strip()


def match_usergroup(
    groups: list[dict[str, Any]], query: str
) -> dict[str, Any] | None:
    """Find a usergroup by id, @handle, name, or a unique substring."""
    needle = _group_needle(query).lower()
    if not needle:
        return None
    for group in groups:
        if str(group.get("id") or "").lower() == needle:
            return group
    for group in groups:
        handle = str(group.get("handle") or "").lstrip("@").lower()
        name = str(group.get("name") or "").strip().lstrip("@").lower()
        if needle in {handle, name}:
            return group
    matches = [
        group
        for group in groups
        if needle
        in " ".join(
            str(group.get(key) or "")
            for key in ("id", "handle", "name", "description")
        ).lower()
    ]
    return matches[0] if len(matches) == 1 else None


async def resolve_ping_group(
    client, query: str, *, default_id: str | None = None
) -> tuple[dict[str, Any] | None, str]:
    """Resolve a ping group name/id to its Slack usergroup record."""
    raw = (query or "").strip()
    groups = await all_usergroups(client)
    if groups is None:
        return None, (
            "couldn't list ping groups: the user token needs the "
            "`usergroups:read` scope (reinstall the app from the manifest)."
        )
    if not raw:
        if default_id:
            for group in groups:
                if str(group.get("id") or "") == default_id:
                    return group, ""
            return {"id": default_id, "handle": "", "name": default_id}, ""
        if len(groups) == 1:
            return groups[0], ""
        if not groups:
            return None, "this workspace has no ping groups yet. create one first."
        names = ", ".join(
            "@" + str(group.get("handle") or group.get("id")) for group in groups[:12]
        )
        return None, f"which ping group? available: {names}"
    group = match_usergroup(groups, raw)
    if group is None:
        return None, f"could not find a ping group matching {raw!r}."
    return group, ""


def group_label(group: dict[str, Any]) -> str:
    handle = str(group.get("handle") or "").strip()
    if handle:
        return "@" + handle.lstrip("@")
    return str(group.get("name") or group.get("id") or "ping group")


# --------------------------------------------------------------- group buttons
def group_button_blocks(
    group_id: str,
    *,
    mode: str = "join",
    label: str = "",
) -> list[dict[str, Any]]:
    """Action block for join/leave/panel user-group buttons."""
    elements: list[dict[str, Any]] = []
    suffix = f" {label}" if label else ""
    if mode in {"join", "panel"}:
        elements.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f":bell: join{suffix}"[:75],
                    "emoji": True,
                },
                "style": "primary",
                "action_id": GROUP_JOIN_ACTION,
                "value": group_id,
            }
        )
    if mode in {"leave", "panel"}:
        elements.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f":wave: leave{suffix}"[:75],
                    "emoji": True,
                },
                "action_id": GROUP_LEAVE_ACTION,
                "value": group_id,
            }
        )
    return [{"type": "actions", "elements": elements}]


async def _reply(
    body: dict[str, Any] | None,
    respond,
    client,
    text: str,
) -> None:
    """Send a clicker-only response without touching the original message."""
    if respond is not None:
        try:
            await respond(text=text, replace_original=False)
            return
        except Exception:  # noqa: BLE001 - fall back to an ephemeral post
            logger.debug("respond failed for a spawned button", exc_info=True)
    body = body or {}
    channel = (body.get("container") or {}).get("channel_id") or (
        body.get("channel") or {}
    ).get("id")
    user_id = (body.get("user") or {}).get("id")
    if channel and user_id and client is not None:
        await post_ephemeral(client, channel, user_id, text)


async def on_group_join(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    group = str(action.get("value") or "").strip()
    if not user_id or not group:
        return
    if runtime.user_client is None:
        await _reply(
            body,
            respond,
            client,
            join_text("failed"),
        )
        return
    result = await ensure_usergroup_member(runtime.user_client, group, user_id)
    await _reply(body, respond, client, join_text(result))


async def on_group_leave(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    group = str(action.get("value") or "").strip()
    if not user_id or not group:
        return
    if runtime.user_client is None:
        await _reply(
            body,
            respond,
            client,
            leave_text("failed"),
        )
        return
    result = await ensure_usergroup_not_member(runtime.user_client, group, user_id)
    await _reply(body, respond, client, leave_text(result))


__all__ = [
    "GROUP_JOIN_ACTION",
    "GROUP_LEAVE_ACTION",
    "group_button_blocks",
    "group_label",
    "match_usergroup",
    "on_group_join",
    "on_group_leave",
    "register",
    "resolve_ping_group",
]
