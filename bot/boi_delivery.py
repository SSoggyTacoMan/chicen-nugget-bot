"""Deliver chat replies under Boi's name through the bot app.

The bot app has the useful scopes (customize, buttons, files) while the Boi
account has the presence and typing session. Chat replies therefore use the bot
app for delivery and Boi's name/avatar for display. Boi's own user client is
still used where the bot app cannot reach: a 1:1 DM with the Boi account.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from slack_sdk.web.async_client import AsyncWebClient

from bot.runtime import runtime
from bot.slack_api import post, user_display


async def boi_customization(client: AsyncWebClient | None) -> dict[str, str]:
    """Name and avatar for ``chat:write.customize``, or {} when unavailable."""
    if client is None:
        return {}
    token = getattr(client, "token", "")
    if not isinstance(token, str) or not token:
        return {}
    if token.startswith("xoxp-") or token.startswith("xoxc-"):
        # Boi's own user session or the owner's native token.
        return {}
    if not token.startswith("xoxb-"):
        return {}
    user_id = getattr(runtime, "user_id", "")
    if not isinstance(user_id, str) or not user_id:
        return {}
    return await user_display(client, user_id)


async def post_as_boi(
    client: AsyncWebClient | None,
    channel: str,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
    thread_ts: str | None = None,
    notification_text: str | None = None,
) -> dict[str, Any] | None:
    """Post a normal chat message as Boi, using whichever client can reach it."""
    if client is None:
        return None
    display = await boi_customization(client)
    return await post(
        client,
        channel,
        text,
        blocks=blocks,
        thread_ts=thread_ts,
        username=display.get("username"),
        icon_url=display.get("icon_url"),
        notification_text=notification_text,
    )


@asynccontextmanager
async def boi_typing(channel: str, thread_ts: str | None = None):
    """Show Boi's native typing indicator around a bot-app turn."""
    gateway = getattr(runtime, "user_gateway", None)
    if gateway is None:
        yield
        return
    async with gateway.typing(channel, thread_ts):
        yield
