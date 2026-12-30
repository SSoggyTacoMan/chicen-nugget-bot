"""``/nugget stop``: cancel an in-flight agent turn."""

from __future__ import annotations

import logging

from typing import Any

from bot.ai.turns import registry
from bot.runtime import runtime
from bot.slack_api import post_ephemeral
from bot.utils.text import stop_request_kind

logger = logging.getLogger(__name__)
_seen_stops: dict[tuple[str, str], None] = {}


def claim_stop(event: dict[str, Any]) -> bool:
    ts = event.get("ts")
    if not ts:
        return True
    key = (event.get("channel") or "", ts)
    if key in _seen_stops:
        return False
    _seen_stops[key] = None
    if len(_seen_stops) > 2048:
        _seen_stops.pop(next(iter(_seen_stops)))
    return True


async def maybe_stop_turn(
    event: dict[str, Any], client, *, addressed_room: bool = False
) -> bool:
    """Let "chicen stop", "@bot stop" or a bare "stop" act like ``/nugget stop``.

    ``addressed_room`` marks places where every message already addresses the
    bot (DMs, the control channel), so a bare "stop" there is unambiguous.
    Elsewhere a bare stop only counts inside a thread, and only ever cancels a
    turn that is actually running for that person - admins can stop anyone's,
    matching the slash command. Returns True when the message was handled.
    """
    kind = stop_request_kind(
        event.get("text") or "",
        bot_user_id=runtime.bot_user_id or "",
        assistant_user_id=runtime.user_id or "",
    )
    if kind is None:
        return False
    thread_ts = event.get("thread_ts")
    if not addressed_room and kind == "bare" and not thread_ts:
        # "stop" between people at channel root is not for the bot.
        return False
    if not claim_stop(event):
        return True
    settings = runtime.settings
    user_id = event.get("user") or ""
    channel_id = event.get("channel") or user_id
    is_admin = user_id == settings.owner_user_id or settings.is_admin(user_id)
    cancelled = registry.cancel_for(
        channel_id=channel_id,
        thread_ts=thread_ts,
        user_id=user_id,
        is_admin=is_admin,
    )
    if cancelled:
        noun = "turn" if cancelled == 1 else "turns"
        text = f"stopped {cancelled} {noun}. the conversation lock is released."
        logger.info("stop message cancelled %s turn(s) in %s", cancelled, channel_id)
        await post_ephemeral(client, channel_id, user_id, text)
        return True
    if not addressed_room and kind == "bare":
        # Nobody is running here, so it was probably aimed at a human.
        return False
    await post_ephemeral(client, channel_id, user_id, "nothing is running here right now.")
    return True


async def cmd_stop(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    thread_ts = (command.get("thread_ts") or "").strip() or None
    is_admin = user_id == settings.owner_user_id or settings.is_admin(user_id)

    cancelled = registry.cancel_for(
        channel_id=channel_id,
        thread_ts=thread_ts,
        user_id=user_id,
        is_admin=is_admin,
    )
    if cancelled:
        noun = "turn" if cancelled == 1 else "turns"
        text = f"stopped {cancelled} {noun}. the conversation lock is released."
        logger.info("stop command cancelled %s turn(s) in %s", cancelled, channel_id)
    else:
        text = "nothing is running here right now."
    await post_ephemeral(client, channel_id, user_id, text)


__all__ = ["cmd_stop"]
