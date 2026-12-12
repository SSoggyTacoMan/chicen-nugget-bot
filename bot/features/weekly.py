"""Optional Monday journal recap from stored recap entries."""

from __future__ import annotations

import logging
from datetime import timedelta

from bot import message_stats
from bot.runtime import runtime
from bot.utils.text import escape_mrkdwn

logger = logging.getLogger(__name__)


async def build_weekly() -> str | None:
    db = runtime.db
    owner = getattr(runtime.settings, "owner_user_id", "")
    if db is None or not owner:
        return None
    since = (message_stats.today() - timedelta(days=6)).isoformat()
    rows = db.recap_entries(owner, since=since)
    if not rows:
        return None
    facts = "\n".join(
        f"{row['day']} ({row.get('kind') or 'recap'}): "
        + escape_mrkdwn(" ".join(str(row.get("text") or "").split())[:1200])
        for row in rows[:12]
    )
    if getattr(runtime.settings, "ai_enabled", False) and runtime.agent is not None:
        text = await runtime.agent.complete(
            system=(
                "write a short Monday recap DM to the owner from their last seven "
                "days of recap entries. 2-4 sentences: themes, what shipped, what "
                "stalled, and one question for the week. use only these facts, no "
                "preamble, no bullet dump."
            ),
            text="recap entries:\n" + facts,
            max_tokens=260,
            temperature=0.5,
            user_id=owner,
        )
        if text and text.strip():
            return text.strip()
    return "last seven days:\n" + facts


async def cmd_weekly(ack, command, client) -> None:
    from bot.slack_api import post_ephemeral

    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != runtime.settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can build the weekly recap.")
        return
    text = await build_weekly()
    await post_ephemeral(
        client, channel_id, user_id, text or "no recap entries in the last seven days."
    )


__all__ = ["build_weekly", "cmd_weekly"]
