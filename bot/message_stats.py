"""How many Slack messages the owner sent, without reading their content.

Slack's search API returns a `total` for a query, so a count needs one search
with `count=1`: no message bodies are copied into the bot. The owner's native
token sees private channels and DMs; boi's token is narrower; the bot token may
not be allowed to search at all. Finished days are cached in SQLite so a 14-day
average costs one search per day, not fourteen every time.

Inspired by noodle's `message_stats` and daily recap count.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from bot.runtime import runtime
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 14
MAX_DAYS = 60
# A recap posted after midnight still belongs to the evening before.
RECAP_CUTOFF_HOUR = 5


def today() -> date:
    return datetime.now(tzinfo()).date()


def day_for_ts(ts: str | float | None, *, cutoff_hour: int = RECAP_CUTOFF_HOUR) -> date:
    """The day a late-night message is about, not the clock day."""
    if ts is None:
        return today()
    try:
        when = datetime.fromtimestamp(float(ts), tzinfo())
    except (TypeError, ValueError, OSError):
        return today()
    if when.hour < max(0, cutoff_hour):
        return (when - timedelta(days=1)).date()
    return when.date()


def parse_day(text: str | None) -> date | None:
    raw = (text or "").strip().lower()
    if not raw or raw == "today":
        return today()
    if raw == "yesterday":
        return today() - timedelta(days=1)
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def counting_client():
    """Owner token first: it is the only one that sees the owner's DMs."""
    return runtime.owner_client or runtime.user_client or runtime.client


async def messages_sent_on(
    day: date,
    *,
    user_id: str | None = None,
    client=None,
) -> int:
    """Total messages sent by the user on a day. -1 means the count failed."""
    user = user_id or runtime.settings.owner_user_id
    if not user:
        return -1
    client = client or counting_client()
    if client is None:
        return -1
    query = f"from:<@{user}> on:{day.isoformat()}"
    try:
        response = await client.search_messages(query=query, count=1)
    except Exception:  # noqa: BLE001 - a failed search is not zero messages
        logger.warning("message count search failed for %s", day, exc_info=True)
        return -1
    if hasattr(response, "get") and response.get("ok") is False:
        logger.warning("message count search rejected: %s", response.get("error"))
        return -1
    messages = response.get("messages") if hasattr(response, "get") else {}
    if not isinstance(messages, dict):
        return -1
    total = messages.get("total")
    if total is None:
        matches = messages.get("matches")
        return len(matches) if isinstance(matches, list) else -1
    try:
        return max(0, int(total))
    except (TypeError, ValueError):
        return -1


async def messages_sent_cached(
    day: date, *, user_id: str | None = None, client=None
) -> int:
    user = user_id or runtime.settings.owner_user_id
    db = runtime.db
    if db is not None and user and day < today():
        cached = db.message_count(user, day.isoformat())
        if cached is not None:
            return cached
    count = await messages_sent_on(day, user_id=user, client=client)
    if db is not None and user and count >= 0 and day < today():
        db.set_message_count(user, day.isoformat(), count)
    return count


async def average_per_day(
    days: int = DEFAULT_DAYS,
    *,
    end_day: date | None = None,
    user_id: str | None = None,
    client=None,
    fill: bool = True,
) -> tuple[float | None, int]:
    """Average over full days before `end_day` (default today). Returns (avg, n)."""
    days = max(1, min(MAX_DAYS, int(days or DEFAULT_DAYS)))
    end = (end_day or today()) - timedelta(days=1)
    values: list[int] = []
    for offset in range(days):
        day = end - timedelta(days=offset)
        if not fill and runtime.db is not None and user_id:
            cached = runtime.db.message_count(user_id, day.isoformat())
            if cached is not None:
                values.append(cached)
            continue
        count = await messages_sent_cached(day, user_id=user_id, client=client)
        if count >= 0:
            values.append(count)
    if not values:
        return None, 0
    return sum(values) / len(values), len(values)


def day_label(day: date) -> str:
    if day == today():
        return "today"
    if day == today() - timedelta(days=1):
        return "yesterday"
    return day.isoformat()


async def format_stats(
    *,
    day: date | None = None,
    days: int = DEFAULT_DAYS,
    user_id: str | None = None,
) -> str:
    day = day or today()
    count = await messages_sent_cached(day, user_id=user_id)
    avg, samples = await average_per_day(days, end_day=day, user_id=user_id)
    lines = [f"*slack messages · {day_label(day)}*"]
    if count < 0:
        lines.append(
            "• couldn't count that day. the search failed, or no connected token can search."
        )
    else:
        lines.append(f"• sent: *{count}*")
    if avg is not None:
        lines.append(
            f"• {days}-day average: *{avg:.0f}/day* ({samples} "
            f"{'day' if samples == 1 else 'days'} counted)"
        )
    elif count >= 0:
        lines.append("• no finished days to average yet.")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_DAYS",
    "MAX_DAYS",
    "RECAP_CUTOFF_HOUR",
    "average_per_day",
    "counting_client",
    "day_for_ts",
    "day_label",
    "format_stats",
    "messages_sent_cached",
    "messages_sent_on",
    "parse_day",
    "today",
]
