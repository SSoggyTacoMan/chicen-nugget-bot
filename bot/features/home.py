"""The App Home tab: a read-only status surface with two useful buttons."""

from __future__ import annotations

import logging
import os
from typing import Any

from bot.ai.budget import utc_day
from bot import message_stats
from bot.ai.turns import registry
from bot.features.feedback import format_quality
from bot.features.stats import format_uptime
from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral

logger = logging.getLogger(__name__)


def _model(db: Any, settings: Any, key: str, default: str = "") -> str:
    override = db.kv_get(f"config:{key}") if db is not None else None
    return str(override or getattr(settings, key, default) or default)


def _short(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _status_line(db: Any, settings: Any) -> str:
    bot_model = _model(db, settings, "ai_model", "not set")
    boi_model = _model(db, settings, "ai_assistant_model", "not set")
    code_model = _model(db, settings, "ai_code_model", "not set")
    return (
        f"• bot `{bot_model}` · boi `{boi_model}` · code `{code_model}`\n"
        f"• ai {'on' if getattr(settings, 'ai_enabled', False) else 'off'} · "
        f"up {format_uptime(runtime.started_at)}"
    )


def _usage_line(db: Any, settings: Any) -> str:
    day = utc_day()
    spent = db.ai_spend(day) if db is not None else 0.0
    calls = db.ai_calls(day) if db is not None else 0
    limit = float(getattr(settings, "ai_daily_budget_usd", 0) or 0)
    per_user = float(getattr(settings, "ai_user_daily_budget_usd", 0) or 0)
    cap = f" / ${limit:.2f}" if limit else ""
    return (
        f"• today: *${spent:.2f}*{cap} · {calls} ai calls\n"
        f"• per-user cap: ${per_user:.2f}"
    )


def _counts_line(db: Any) -> str:
    if db is None:
        return "• database not ready"
    stats = db.stats()
    return (
        f"• {stats.get('members', 0)} members · {stats.get('messages', 0)} turns · "
        f"{stats.get('notes', 0)} notes · {stats.get('feedback', 0)} feedback rows\n"
        f"• {stats.get('reminders', 0)} reminders · {stats.get('tasks', 0)} open tasks · "
        f"{stats.get('open_polls', 0)} open polls"
    )


def _personal_lines(db: Any, user_id: str) -> str:
    if db is None:
        return "• no database"
    reminders = db.list_reminders(user_id)
    tasks = db.list_tasks(user_id)
    next_reminder = ""
    if reminders:
        next_reminder = _short(reminders[0].get("text") or "", 80)
    return (
        f"• {len(tasks)} open tasks · {len(reminders)} reminders"
        + (f" · next: {next_reminder}" if next_reminder else "")
    )


def _quality_lines(db: Any) -> str:
    if db is None:
        return "• no database"
    text = format_quality(db, 7)
    lines = [line for line in text.splitlines() if line.startswith("•")]
    return "\n".join(lines[:4]) if lines else "• no ratings yet"


def _feature_lines(db: Any) -> str:
    if db is None:
        return "• no database"
    help_count = len(db.list_help_channels())
    anchor_count = len(db.anchors())
    snippet_count = len(db.list_snippets())
    faq_count = len(db.list_faq(500))
    mcp_count = len(db.mcp_servers())
    return (
        f"• {help_count} help channels · {faq_count} FAQ entries\n"
        f"• {anchor_count} anchors · {snippet_count} snippets · {mcp_count} MCP servers"
    )


def _db_size(db: Any) -> str:
    try:
        size = os.path.getsize(db.path)
    except Exception:
        return "unknown"
    if size > 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / 1024:.0f} KB"


def build_home(
    db: Any, settings: Any, user_id: str, *, message_line: str = ""
) -> list[dict[str, Any]]:
    """Pure-ish Block Kit builder for the operator Home tab, unit-testable."""
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": str(getattr(settings, "bot_name", "chicen nugget"))},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"home for <@{user_id}> · `{_db_size(db)}` database",
                }
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "*runtime*\n" + _status_line(db, settings)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*spend*\n" + _usage_line(db, settings)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*workspace*\n" + _counts_line(db)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*you*\n" + _personal_lines(db, user_id)}},
        *(
            [{"type": "section", "text": {"type": "mrkdwn", "text": "*messages*\n" + message_line}}]
            if message_line
            else []
        ),
        {"type": "section", "text": {"type": "mrkdwn", "text": "*quality · 7 days*\n" + _quality_lines(db)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*surfaces*\n" + _feature_lines(db)}},
        {"type": "divider"},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "nugget_home_refresh",
                    "text": {"type": "plain_text", "text": "Refresh"},
                },
                {
                    "type": "button",
                    "action_id": "nugget_home_stop",
                    "text": {"type": "plain_text", "text": "Stop my turns"},
                    "style": "danger",
                },
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "settings live in `/nugget setup` and `/nugget config` · `/nugget stop` works in a thread",
                }
            ],
        },
    ]
    return blocks[:50]


def _operator(user_id: str) -> bool:
    """True when the Home tab may show spend, quality and workspace counts."""
    settings = runtime.settings
    if not user_id:
        return False
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    is_admin = getattr(settings, "is_admin", None)
    return bool(is_admin(user_id)) if callable(is_admin) else False


def _owner_private(user_id: str) -> bool:
    """Owner-only stats (message counts) follow ADMIN_PRIVATE_ACCESS."""
    settings = runtime.settings
    if not user_id:
        return False
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    access = getattr(settings, "private_access", None)
    return bool(access(user_id)) if callable(access) else False


def build_guest_home(db: Any, settings: Any, user_id: str) -> list[dict[str, Any]]:
    """A minimal Home tab for ordinary members.

    The full tab exposes AI spend, database size, workspace totals and answer
    quality, which belong to the operator. Everyone still gets their own tasks,
    reminders and the stop button.
    """
    return [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": str(getattr(settings, "bot_name", "chicen nugget")),
            },
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"home for <@{user_id}>" if user_id else "home"}
            ],
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*you*\n" + _personal_lines(db, user_id)},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*commands*\n"
                    "• `/nugget help` shows everything\n"
                    "• `/nugget todo` lists your tasks\n"
                    "• `/nugget reminders` lists your reminders\n"
                    "• `/nugget mute` stops replies to you"
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "nugget_home_stop",
                    "text": {"type": "plain_text", "text": "Stop my turns"},
                    "style": "danger",
                }
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "spend, quality and workspace stats are visible to the owner",
                }
            ],
        },
    ]


async def _message_line() -> str:
    owner = getattr(runtime.settings, "owner_user_id", "")
    if not owner:
        return ""
    try:
        count = await message_stats.messages_sent_cached(message_stats.today())
        avg, samples = await message_stats.average_per_day(14, user_id=owner, fill=False)
    except Exception:  # noqa: BLE001 - the Home tab still works without this
        return ""
    if count < 0:
        return "• couldn't count today's messages."
    line = f"• today: *{count}*"
    if avg is not None and samples:
        line += f" · cached {samples}-day average: *{avg:.0f}/day*"
    return line


async def publish_home(client: Any, user_id: str) -> None:
    try:
        operator = _operator(user_id)
        message_line = await _message_line() if _owner_private(user_id) else ""
        blocks = (
            build_home(
                runtime.db,
                runtime.settings,
                user_id,
                message_line=message_line,
            )
            if operator
            else build_guest_home(runtime.db, runtime.settings, user_id)
        )
        await client.views_publish(
            user_id=user_id,
            view={
                "type": "home",
                "blocks": blocks,
            },
        )
    except Exception:  # noqa: BLE001 - App Home is optional
        logger.warning("could not publish App Home for %s", user_id, exc_info=True)


async def on_app_home_opened(event: dict[str, Any], client) -> None:
    if event.get("tab") not in {None, "home"}:
        return
    user_id = event.get("user") or ""
    if user_id:
        await publish_home(client, user_id)


async def cmd_home(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id:
        await publish_home(client, user_id)
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "updated the Home tab. open the app's Home tab to see it.",
    )


async def on_home_refresh(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if user_id:
        await publish_home(client, user_id)


async def _dm_channel(client: Any, user_id: str) -> str:
    try:
        response = await client.conversations_open(users=[user_id])
        channel = (response.get("channel") or {}).get("id") if hasattr(response, "get") else None
        if channel:
            return str(channel)
    except Exception:  # noqa: BLE001 - fall back to the user id
        logger.debug("could not open a DM with %s", user_id, exc_info=True)
    return user_id


async def on_home_stop(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not user_id:
        return
    cancelled = registry.cancel_user(user_id)
    text = f"stopped {cancelled} turn{'s' if cancelled != 1 else ''}." if cancelled else "nothing was running."
    await post_ephemeral(client, await _dm_channel(client, user_id), user_id, text)
    await publish_home(client, user_id)


def register(app) -> None:
    app.event("app_home_opened")(on_app_home_opened)
    app.action("nugget_home_refresh")(on_home_refresh)
    app.action("nugget_home_stop")(on_home_stop)


__all__ = [
    "build_guest_home",
    "build_home",
    "cmd_home",
    "on_app_home_opened",
    "on_home_refresh",
    "on_home_stop",
    "publish_home",
    "register",
]
