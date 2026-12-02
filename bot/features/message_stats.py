"""``/nugget messages``: the owner's Slack message count and daily average."""

from __future__ import annotations

import logging

from bot import message_stats
from bot.runtime import runtime
from bot.slack_api import post_ephemeral

logger = logging.getLogger(__name__)


async def cmd_messages(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if not (
        user_id == settings.owner_user_id
        or (settings.is_admin(user_id) and settings.admin_private_access)
    ):
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            "only the owner can read their message stats.",
        )
        return
    text = (command.get("text") or "").strip()
    token = text.split()[0] if text else "today"
    day = message_stats.parse_day(token)
    if day is None:
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            "use `/nugget messages [today|yesterday|YYYY-MM-DD]`.",
        )
        return
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        await message_stats.format_stats(day=day),
    )


__all__ = ["cmd_messages"]
