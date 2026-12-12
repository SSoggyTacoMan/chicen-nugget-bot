"""Quiet a channel or thread until someone mentions the bot.

This is the small, place-scoped cousin of ``/nugget mute``: that one stops the
bot replying to a person everywhere, while this one stops unprompted and
thread-follow-up replies in one channel or thread. A real @mention clears the
mute and brings the bot back, so a quiet place is never a dead end.

Inspired by noodle's "shut up noodle" thread/channel mute
(https://github.com/MatthiasLubbertsen/noodle).
"""

from __future__ import annotations

import logging

from bot.utils.text import inline_code
from typing import Any

logger = logging.getLogger(__name__)


def place_for(channel_id: str | None, thread_ts: str | None = None) -> str:
    """A thread's key when inside one, otherwise the channel's key."""
    return str(thread_ts or channel_id or "")


def is_muted(db: Any, channel_id: str | None, thread_ts: str | None = None) -> bool:
    """Fail open: a broken mute table must not stop normal replies."""
    if db is None:
        return False
    try:
        return bool(db.is_place_muted(place_for(channel_id, thread_ts)))
    except Exception:  # noqa: BLE001
        logger.debug("could not read muted places", exc_info=True)
        return False


def mute(
    db: Any,
    channel_id: str | None,
    thread_ts: str | None,
    *,
    created_by: str = "",
) -> str:
    place = place_for(channel_id, thread_ts)
    if not place:
        return ""
    kind = "thread" if thread_ts else "channel"
    db.mute_place(place, kind=kind, created_by=created_by)
    logger.info("muted %s %s", kind, place)
    return place


def unmute(db: Any, channel_id: str | None, thread_ts: str | None = None) -> bool:
    place = place_for(channel_id, thread_ts)
    if not place:
        return False
    removed = bool(db.unmute_place(place))
    if removed:
        logger.info("unmuted place %s", place)
    return removed


def describe(db: Any, limit: int = 20) -> str:
    try:
        rows = db.muted_places()
    except Exception:  # noqa: BLE001
        return "could not read muted places."
    if not rows:
        return "no muted channels or threads."
    lines = ["*muted channels and threads*"]
    for row in rows[:limit]:
        place = str(row.get("place") or "")
        kind = str(row.get("kind") or "channel")
        if kind == "thread":
            lines.append(f"• thread `{inline_code(place)}`")
        else:
            lines.append(f"• <#{place}>")
    if len(rows) > limit:
        lines.append(f"…and {len(rows) - limit} more")
    lines.append("a real @mention clears a mute.")
    return "\n".join(lines)


__all__ = ["describe", "is_muted", "mute", "place_for", "unmute"]
