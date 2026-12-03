"""Admin bans, checked across messages, reactions, commands and shortcuts."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from bot.runtime import runtime
from bot.slack_api import post_ephemeral
from bot.utils.text import extract_id
from bot.utils.timeparse import parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

_DURATION = re.compile(r"^\d+(?:m|h|d|w)$", re.IGNORECASE)


def is_banned(user_id: str | None) -> bool:
    if not user_id or runtime.db is None:
        return False
    try:
        row = runtime.db.ban_for(user_id)
        return isinstance(row, dict)
    except Exception:  # noqa: BLE001 - a broken table must not block chat
        return False


async def cmd_ban(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if not (user_id == settings.owner_user_id or settings.is_admin(user_id)):
        await post_ephemeral(client, channel_id, user_id, "only the owner/admin can ban someone.")
        return
    db = runtime.db
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip()
    target_raw, _, rest = text.partition(" ")
    target = extract_id(target_raw, "@")
    if not target:
        await post_ephemeral(
            client, channel_id, user_id, "use `/nugget ban @user [90m|12h|7d|perm] [reason]`."
        )
        return
    if target == settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "i won't ban the owner.")
        return
    rest = rest.strip()
    duration = ""
    if rest:
        first, _, tail = rest.partition(" ")
        if _DURATION.match(first) or first.lower() in {"perm", "forever"}:
            duration = first
            rest = tail.strip()
    expires = None
    if duration and duration.lower() not in {"perm", "forever"}:
        parsed = parse_when(duration, tz=tzinfo(), require_rest=False)
        if parsed is None:
            await post_ephemeral(client, channel_id, user_id, "couldn't read that duration.")
            return
        expires = parsed.when.isoformat(timespec="seconds")
    db.add_ban(target, reason=rest[:500], created_by=user_id, expires_at=expires)
    suffix = f" for {duration}" if duration else ""
    await post_ephemeral(
        client, channel_id, user_id, f"banned <@{target}>{suffix}. " + (rest or "no reason given.")
    )


async def cmd_unban(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if not (user_id == settings.owner_user_id or settings.is_admin(user_id)):
        await post_ephemeral(client, channel_id, user_id, "only the owner/admin can unban someone.")
        return
    target = extract_id((command.get("text") or "").strip(), "@")
    if not target or runtime.db is None:
        await post_ephemeral(client, channel_id, user_id, "use `/nugget unban @user`.")
        return
    removed = runtime.db.remove_ban(target)
    await post_ephemeral(
        client, channel_id, user_id, f"unbanned <@{target}>." if removed else "that person wasn't banned."
    )


async def cmd_bans(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if not (user_id == settings.owner_user_id or settings.is_admin(user_id)):
        await post_ephemeral(client, channel_id, user_id, "only the owner/admin can list bans.")
        return
    rows = runtime.db.bans() if runtime.db else []
    if not rows:
        await post_ephemeral(client, channel_id, user_id, "no active bans.")
        return
    lines = ["*active bans*"]
    for row in rows[:30]:
        expiry = row.get("expires_at") or "permanent"
        lines.append(
            f"• <@{row['user_id']}> · {expiry} · {str(row.get('reason') or 'no reason')[:100]}"
        )
    await post_ephemeral(client, channel_id, user_id, "\n".join(lines))


__all__ = ["cmd_ban", "cmd_bans", "cmd_unban", "is_banned"]
