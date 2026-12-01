"""``/nugget stop``: cancel an in-flight agent turn."""

from __future__ import annotations

import logging

from bot.ai.turns import registry
from bot.runtime import runtime
from bot.slack_api import post_ephemeral

logger = logging.getLogger(__name__)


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
