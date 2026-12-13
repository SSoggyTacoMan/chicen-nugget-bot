"""Canned replies (`?name`) for staff, managed without a deploy.

Nephthys calls these macros. In chicen they are deliberately small: a name, a
body, placeholders for the asker/channel, and a use counter. Only admins,
moderators and the owner can create or trigger them, and an unknown name is
ignored rather than posted as an error in the channel.
"""

from __future__ import annotations

import logging
import re

from bot.features.bans import is_banned
from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral
from bot.utils.text import disarm_broadcasts, disarm_mentions, escape_mrkdwn, is_ignored_message

logger = logging.getLogger(__name__)

TRIGGER = re.compile(r"^\?(?P<name>[a-z0-9][a-z0-9_-]{0,39})(?:\s|$)", re.IGNORECASE)
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_BODY = 3000
_MAX_SNIPPETS = 200


def normalize_name(raw: str) -> str:
    name = (raw or "").strip().lstrip("?").lower().replace(" ", "-")
    return name if _NAME.match(name) else ""


def is_snippet_trigger(text: str | None) -> bool:
    return bool(TRIGGER.match((text or "").strip()))


def _allowed(user_id: str) -> bool:
    settings = runtime.settings
    return user_id == settings.owner_user_id or settings.can_moderate(user_id)


def expand(body: str, *, user_id: str, channel_id: str) -> str:
    return (
        (body or "")
        .replace("{user}", f"<@{user_id}>")
        .replace("{channel}", f"<#{channel_id}>")
    )


async def cmd_snippet(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    db = runtime.db
    if not _allowed(user_id):
        await post_ephemeral(
            client, channel_id, user_id, "only the owner, admins and moderators can manage snippets."
        )
        return
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = (action or "list").lower()
    rest = rest.strip()

    if action in {"list", "show", ""}:
        rows = db.list_snippets(_MAX_SNIPPETS)
        if not rows:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "no snippets yet. add one with `/nugget snippet add welcome hey {user}, welcome!`.",
            )
            return
        lines = [f"*snippets · {len(rows)}*"]
        lines += [
            f"• `?{row['name']}` · {row['uses']} uses · {escape_mrkdwn(str(row['body'])[:100])}"
            for row in rows
        ]
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return

    if action == "add":
        raw_name, _, body = rest.partition(" ")
        name = normalize_name(raw_name)
        body = body.strip()
        if not name or not body:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "use `/nugget snippet add <name> <reply>`. placeholders: `{user}`, `{channel}`.",
            )
            return
        if len(body) > MAX_BODY:
            await post_ephemeral(
                client, channel_id, user_id, f"that reply is longer than {MAX_BODY} chars."
            )
            return
        existing = db.snippet(name)
        db.add_snippet(name, body, created_by=user_id)
        verb = "updated" if existing else "added"
        await post_ephemeral(
            client, channel_id, user_id, f"{verb} `?{name}`. trigger it with `?{name}` in a thread."
        )
        return

    if action in {"remove", "rm", "delete"}:
        name = normalize_name(rest.split()[0] if rest else "")
        if not name:
            await post_ephemeral(
                client, channel_id, user_id, "use `/nugget snippet remove <name>`."
            )
            return
        if db.delete_snippet(name):
            await post_ephemeral(client, channel_id, user_id, f"removed `?{name}`.")
        else:
            await post_ephemeral(client, channel_id, user_id, f"no snippet `?{name}`.")
        return

    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "snippet commands: `list`, `add <name> <reply>`, `remove <name>`.",
    )


async def on_snippet_message(event: dict, client) -> None:
    """Answer a `?name` from staff without waking the agent."""
    if event.get("subtype") and event.get("subtype") != "file_share":
        return
    if event.get("bot_id"):
        return
    if event.get("channel_type") not in {"channel", "group"}:
        return
    db = runtime.db
    if db is None:
        return
    user_id = event.get("user") or ""
    channel = event.get("channel") or ""
    if not user_id or not channel or not _allowed(user_id):
        return
    if db.is_opted_out(user_id) or is_banned(user_id):
        return
    text = event.get("text") or ""
    if is_ignored_message(text):
        return
    match = TRIGGER.match(text.strip())
    if not match:
        return
    name = normalize_name(match.group("name"))
    if not name:
        return
    row = db.snippet(name)
    if row is None:
        logger.debug("unknown snippet ?%s in %s", name, channel)
        return
    body = expand(
        disarm_mentions(disarm_broadcasts(row["body"])), user_id=user_id, channel_id=channel
    )
    if not body.strip():
        return
    target = event.get("thread_ts") or event.get("ts")
    posted = await post(client, channel, body[:MAX_BODY], thread_ts=target)
    if isinstance(posted, dict) and posted.get("ts"):
        db.use_snippet(name)


def register(app) -> None:
    # on_snippet_message is called by handlers.on_message: Bolt runs only one
    # listener per event.
    return None


__all__ = [
    "TRIGGER",
    "cmd_snippet",
    "expand",
    "is_snippet_trigger",
    "normalize_name",
    "on_snippet_message",
    "register",
]
