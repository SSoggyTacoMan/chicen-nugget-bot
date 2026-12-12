"""Answer feedback and a small quality dashboard.

A rating is a reaction on a bot message. An answer row stores how that answer
was produced (model, tools, latency, cost) so a later rating can be read next to
the thing that made it. Model-initiated reports share the same table with a
different ``kind``.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any

from bot.db import Database, iso, utcnow
from bot.runtime import runtime
from bot.slack_api import post_ephemeral
from bot.utils.text import escape_mrkdwn
from bot.utils.text import inline_code
from bot.utils.text import disarm_broadcasts

logger = logging.getLogger(__name__)

REPORT_KINDS = {"bug", "praise", "suggestion", "other"}


def record_answer(
    db: Database | None,
    *,
    message_ts: str | None,
    channel_id: str,
    thread_ts: str | None,
    meta: dict[str, Any] | None,
) -> None:
    """Store the provenance of a posted answer so ratings have context."""
    if db is None or not message_ts or not meta:
        return
    try:
        db.add_feedback(
            message_ts=message_ts,
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id="",
            author_id=str(meta.get("author_id") or ""),
            kind="answer",
            model=str(meta.get("model") or ""),
            tools=meta.get("tools") or (),
            latency_ms=int(meta.get("latency_ms") or 0),
            cost_usd=float(meta.get("cost_usd") or 0.0),
        )
    except Exception:  # noqa: BLE001 - feedback must never break a reply
        logger.debug("could not record answer feedback metadata", exc_info=True)


def record_rating(
    db: Database | None,
    *,
    message_ts: str,
    channel_id: str,
    thread_ts: str | None,
    user_id: str,
    rating: int,
) -> None:
    """Record one person's 👍/👎 on a bot message, with the answer metadata."""
    if db is None or not message_ts or not user_id:
        return
    answer = db.feedback_answer(message_ts) or {}
    if not answer:
        # A multi-chunk answer only stores provenance on its first message.
        # A reaction on a later chunk should still inherit that provenance.
        answer = db.latest_feedback_answer(channel_id, thread_ts) or {}
    thread_ts = thread_ts or answer.get("thread_ts")
    tools: list[str] = []
    try:
        raw = answer.get("tools")
        if raw:
            tools = [str(item) for item in json.loads(raw)]
    except (TypeError, ValueError):
        tools = []
    try:
        db.add_feedback(
            message_ts=message_ts,
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id=user_id,
            author_id=str(answer.get("author_id") or ""),
            rating=1 if rating > 0 else -1,
            kind="rating",
            model=str(answer.get("model") or ""),
            tools=tools,
            latency_ms=int(answer.get("latency_ms") or 0),
            cost_usd=float(answer.get("cost_usd") or 0.0),
        )
    except Exception:  # noqa: BLE001 - reactions must stay silent
        logger.debug("could not record feedback rating", exc_info=True)


def remove_rating(
    db: Database | None, *, message_ts: str, user_id: str
) -> None:
    """Clear a rating when the reaction is removed."""
    if db is None or not message_ts or not user_id:
        return
    try:
        db.delete_feedback(message_ts=message_ts, user_id=user_id, kind="rating")
    except Exception:  # noqa: BLE001
        logger.debug("could not remove feedback rating", exc_info=True)


def _parse_days(text: str | None) -> int:
    match = re.search(r"(\d+)", text or "")
    if not match:
        return 7
    return max(1, min(90, int(match.group(1))))


def _rating_context(row: dict[str, Any]) -> str:
    body = _short(str(row.get("body") or ""), 90)
    if body:
        return disarm_broadcasts(escape_mrkdwn(body))
    model = escape_mrkdwn(str(row.get("model") or "unknown model"))
    try:
        tools = json.loads(row.get("tools") or "[]")
    except (TypeError, ValueError):
        tools = []
    if isinstance(tools, list) and tools:
        return f"{model} · {escape_mrkdwn(str(tools[0]))}"
    return model


def _percentile(values: list[int], fraction: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def _short(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    if len(clean) > limit:
        clean = clean[: limit - 1].rstrip() + "…"
    return disarm_broadcasts(clean)


def format_quality(db: Database | None, days: int = 7) -> str:
    """Build the private `/nugget quality` report."""
    if db is None:
        return "the database isn't ready."
    since = iso(utcnow() - timedelta(days=days))
    rows = db.feedback_rows(since)
    answers = [row for row in rows if row["kind"] == "answer"]
    ratings = [
        row for row in rows if row["kind"] == "rating" and row["rating"] is not None
    ]
    reports = [row for row in rows if row["kind"] in REPORT_KINDS]

    lines = [f"*answer quality · last {days} days*"]
    if not answers and not ratings:
        lines.append(
            "no answers or ratings yet. react 👍 or 👎 on a bot reply, or ask me to file a bug."
        )
        return "\n".join(lines)

    if answers:
        latencies = [int(row["latency_ms"] or 0) for row in answers if row["latency_ms"]]
        spend = sum(float(row["cost_usd"] or 0.0) for row in answers)
        per_answer = spend / len(answers) if answers else 0.0
        lines.append(f"• *{len(answers)}* answers recorded")
        if latencies:
            lines.append(
                f"• latency p50 *{_percentile(latencies, 0.50) / 1000:.1f}s* · "
                f"p95 *{_percentile(latencies, 0.95) / 1000:.1f}s*"
            )
        lines.append(
            f"• spend *${spend:.2f}* · *{per_answer * 100:.1f}¢* per answer"
        )

    if ratings:
        positive = sum(1 for row in ratings if int(row["rating"]) > 0)
        negative = sum(1 for row in ratings if int(row["rating"]) < 0)
        people = len({row["user_id"] for row in ratings if row["user_id"]})
        rate = (positive / len(ratings) * 100) if ratings else 0
        lines.append(
            f"• *{len(ratings)}* ratings from *{people}* people · "
            f"👍 *{positive}* · 👎 *{negative}* · *{rate:.0f}%* positive"
        )
    else:
        lines.append("• no ratings yet")

    counts: dict[str, int] = {}
    for row in answers:
        try:
            tools = json.loads(row.get("tools") or "[]")
        except (TypeError, ValueError):
            tools = []
        for name in tools if isinstance(tools, list) else []:
            counts[str(name)] = counts.get(str(name), 0) + 1
    if counts:
        top = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:5]
        lines.append(
            "• top tools: " + ", ".join(f"`{inline_code(str(name))}` ×{count}" for name, count in top)
        )

    recent_negative = [row for row in ratings if int(row["rating"]) < 0][:3]
    if recent_negative:
        lines.append(
            "• recent 👎: "
            + " · ".join(_rating_context(row) for row in recent_negative)
        )

    recent_reports = reports[:3]
    if recent_reports:
        lines.append(
            "• recent reports: "
            + " · ".join(
                f"{row['kind']}: {escape_mrkdwn(_short(str(row.get('body') or 'no detail'), 80))}"
                for row in recent_reports
            )
        )

    return "\n".join(lines)


async def cmd_quality(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if not (user_id == settings.owner_user_id or settings.is_admin(user_id)):
        await post_ephemeral(
            client, channel_id, user_id, "only the owner/admin can read answer quality."
        )
        return
    days = _parse_days(command.get("text"))
    await post_ephemeral(client, channel_id, user_id, format_quality(runtime.db, days))


__all__ = [
    "REPORT_KINDS",
    "cmd_quality",
    "format_quality",
    "record_answer",
    "record_rating",
    "remove_rating",
]
