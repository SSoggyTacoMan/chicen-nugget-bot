"""Owner-only private control channel with the bot app and Boi.

Slack does not let an app join an arbitrary DM between two users. A private
channel gives the owner one DM-like room that both the bot app and the Boi user
account can reach. The bot app answers every message there, and replies are
delivered under Boi's name.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from bot.boi_delivery import post_as_boi
from bot.runtime import runtime
from bot.slack_api import (
    all_channels,
    channel_info,
    error_code,
    post_ephemeral,
)
from bot.utils.text import escape_mrkdwn, extract_id, inline_code, redact_error

logger = logging.getLogger(__name__)

CONTROL_KEY = "config:control_channel_id"
CONTROL_NAME_KEY = "config:control_channel_name"
DEFAULT_NAME = "nugget-control"
DEFAULT_ADOPT_NAME = "agentic-helpers"
MAX_NAME_ATTEMPTS = 6


def control_channel_id(db: Any | None = None, settings: Any | None = None) -> str:
    """The configured control channel, with the SQLite value taking priority."""
    db = db if db is not None else runtime.db
    settings = settings if settings is not None else runtime.settings
    if db is not None:
        stored = db.kv_get(CONTROL_KEY)
        if isinstance(stored, str) and stored.strip():
            value = stored.strip()
            if value.lower() in {"off", "none", "0", "false", "no"}:
                return ""
            return value.upper()
    value = getattr(settings, "control_channel_id", "")
    if isinstance(value, str):
        value = value.strip()
        if value.lower() in {"off", "none", "0", "false", "no"}:
            return ""
        return value
    return ""


def is_control_channel(
    channel: str | None, db: Any | None = None, settings: Any | None = None
) -> bool:
    return bool(channel) and channel.upper() == control_channel_id(db, settings)


def control_channel_name(db: Any | None = None, settings: Any | None = None) -> str:
    """The private channel startup may adopt when no id is configured."""
    db = db if db is not None else runtime.db
    settings = settings if settings is not None else runtime.settings
    if db is not None:
        stored = db.kv_get(CONTROL_NAME_KEY)
        if isinstance(stored, str) and stored.strip():
            name = stored.strip().lstrip("#")
            if name.lower() in {"off", "none", "0", "false", "no"}:
                return ""
            return name
    value = getattr(settings, "control_channel_name", DEFAULT_ADOPT_NAME)
    if isinstance(value, str) and value.strip():
        name = value.strip().lstrip("#")
        if name.lower() in {"off", "none", "0", "false", "no"}:
            return ""
        return name
    return DEFAULT_ADOPT_NAME


async def _private_channels(client) -> list[dict[str, Any]]:
    """Private channels the bot can see, retrying Slack's list rate limit."""
    channels: list[dict[str, Any]] = []
    cursor = None
    for attempt in range(4):
        try:
            while True:
                response = await client.conversations_list(
                    types="private_channel",
                    exclude_archived=True,
                    limit=200,
                    cursor=cursor,
                )
                channels.extend(response.get("channels") or [])
                cursor = (response.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    return channels
        except Exception as exc:  # noqa: BLE001
            if error_code(exc) == "ratelimited" and attempt < 3:
                await asyncio.sleep(attempt + 1)
                channels = []
                cursor = None
                continue
            logger.warning(
                "could not list private channels: %s", error_code(exc) or exc
            )
            return channels
    return channels


async def adopt_existing_control_channel(client, db, settings) -> str:
    """Adopt a private channel that already has the owner and both accounts."""
    if client is None or db is None:
        return ""
    if control_channel_id(db, settings):
        return ""
    stored = db.kv_get(CONTROL_KEY)
    if isinstance(stored, str) and stored.strip().lower() in {
        "off",
        "none",
        "0",
        "false",
        "no",
    }:
        # The owner explicitly turned the control channel off.
        return ""
    wanted = control_channel_name(db, settings).lower()
    if not wanted:
        return ""
    owner = str(getattr(settings, "owner_user_id", "") or "")
    bot = str(getattr(runtime, "bot_user_id", "") or "")
    boi = str(getattr(runtime, "user_id", "") or "")
    if not owner or not bot:
        return ""
    required = {owner, bot} | ({boi} if boi else set())
    for channel in await _private_channels(client):
        if str(channel.get("name") or "").lower() != wanted:
            continue
        if not channel.get("is_private") or not channel.get("is_member"):
            continue
        channel_id = str(channel.get("id") or "")
        if not channel_id:
            continue
        try:
            response = None
            for attempt in range(3):
                try:
                    response = await client.conversations_members(
                        channel=channel_id, limit=200
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    if error_code(exc) == "ratelimited" and attempt < 2:
                        await asyncio.sleep(attempt + 1)
                        continue
                    raise
            members = {
                str(item) for item in ((response or {}).get("members") or [])
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not read members of #%s: %s", wanted, error_code(exc))
            continue
        missing = required - members
        if missing:
            logger.info(
                "not adopting #%s: missing %s", wanted, ", ".join(sorted(missing))
            )
            continue
        db.kv_set(CONTROL_KEY, channel_id)
        logger.info("adopted #%s (%s) as the control channel", wanted, channel_id)
        return channel_id
    return ""


def _channel_name(raw: str) -> str:
    name = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-")
    return (name or DEFAULT_NAME)[:80]


async def _resolve_channel(client, raw: str) -> str:
    channel_id = extract_id(raw, "#")
    if channel_id:
        return channel_id
    wanted = (raw or "").strip().lstrip("#").lower()
    if not wanted:
        return ""
    for channel in await all_channels(client):
        if str(channel.get("name") or "").lower() == wanted:
            return str(channel.get("id") or "")
    return ""


async def _create_channel(client, name: str) -> dict[str, Any] | None:
    for attempt in range(MAX_NAME_ATTEMPTS):
        candidate = name if attempt == 0 else f"{name}-{attempt + 1}"
        try:
            response = await client.conversations_create(
                name=candidate, is_private=True
            )
            channel = response.get("channel") or {}
            if channel.get("id"):
                return channel
        except Exception as exc:  # noqa: BLE001
            if error_code(exc) != "name_taken":
                logger.warning("could not create control channel: %s", error_code(exc))
                return None
    return None


async def _invite(client, channel: str, users: list[str]) -> str:
    errors: list[str] = []
    for user in [item for item in users if item]:
        try:
            await client.conversations_invite(channel=channel, users=user)
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
            if code in {"already_in_channel", "cant_invite_self"}:
                continue
            errors.append(code or redact_error(str(exc), 120)[:120])
    return "; ".join(errors)


async def cmd_control(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    speaker = command.get("user_id") or ""
    channel = command.get("channel_id") or ""
    if speaker != settings.owner_user_id:
        await post_ephemeral(
            client, channel, speaker, "only the owner can manage the control channel."
        )
        return
    if runtime.db is None:
        await post_ephemeral(client, channel, speaker, "database is not available.")
        return

    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = (action or "status").lower()
    if action in {"show", "info"}:
        action = "status"

    if action == "create":
        existing = control_channel_id()
        existing_info = await channel_info(client, existing) if existing else None
        if existing and existing_info and not existing_info.get("is_archived"):
            await post_ephemeral(
                client,
                channel,
                speaker,
                f"the control channel is already <#{existing}>. use `/nugget control off` "
                "first if you want a new one.",
            )
            return
        created = await _create_channel(client, _channel_name(rest))
        if not created:
            await post_ephemeral(
                client,
                channel,
                speaker,
                "couldn't create the private channel. the app needs `channels:manage` "
                "and permission to create private channels.",
            )
            return
        channel_id = str(created["id"])
        users = [settings.owner_user_id, getattr(runtime, "user_id", "")]
        invite_error = await _invite(client, channel_id, users)
        runtime.db.kv_set(CONTROL_KEY, channel_id)
        try:
            await client.conversations_setTopic(
                channel=channel_id,
                topic="private control room for the owner and the nugget bots",
            )
        except Exception:  # noqa: BLE001 - the channel still works
            pass
        await post_as_boi(
            client,
            channel_id,
            "this is the private control room. talk here like a dm: no mention needed, "
            "and replies show up as Boi.",
        )
        note = (
            f"created <#{channel_id}>. add anyone else manually if you want them in it."
            if not invite_error
            else f"created <#{channel_id}>, but the invite needs a hand: `{inline_code(str(invite_error))}`."
        )
        await post_ephemeral(client, channel, speaker, note)
        return

    if action == "set":
        channel_id = await _resolve_channel(client, rest.split()[0] if rest else "")
        if not channel_id:
            await post_ephemeral(
                client, channel, speaker, "usage: `/nugget control set #channel`."
            )
            return
        info = await channel_info(client, channel_id)
        if not info:
            await post_ephemeral(
                client,
                channel,
                speaker,
                "couldn't read that channel. if it's private, invite me first, then "
                "set it again.",
            )
            return
        if not info.get("is_private"):
            await post_ephemeral(
                client,
                channel,
                speaker,
                "that channel is public. the control channel must be private.",
            )
            return
        if info.get("is_archived"):
            await post_ephemeral(
                client,
                channel,
                speaker,
                "that channel is archived. unarchive it first, then set it again.",
            )
            return
        if not info.get("is_member"):
            await post_ephemeral(
                client,
                channel,
                speaker,
                f"i'm not in <#{channel_id}> yet. invite me first, then set it again.",
            )
            return
        invite_error = await _invite(
            client, channel_id, [settings.owner_user_id, getattr(runtime, "user_id", "")]
        )
        runtime.db.kv_set(CONTROL_KEY, channel_id)
        note = (
            f"control channel set to <#{channel_id}>. messages there answer without a "
            "mention and are delivered as Boi."
            if not invite_error
            else f"control channel set to <#{channel_id}>, but the invite needs a hand: "
            f"`{inline_code(str(invite_error))}`."
        )
        await post_ephemeral(client, channel, speaker, note)
        return

    if action == "off":
        runtime.db.kv_set(CONTROL_KEY, "off")
        await post_ephemeral(
            client, channel, speaker, "control channel cleared. normal channel rules apply again."
        )
        return

    if action != "status":
        await post_ephemeral(
            client,
            channel,
            speaker,
            "usage: `/nugget control [create [name]|set #channel|status|off]`.",
        )
        return

    existing = control_channel_id()
    if not existing:
        await post_ephemeral(
            client,
            channel,
            speaker,
            "no control channel yet. `/nugget control create` makes a private room with "
            "you, the bot app and Boi.",
        )
        return
    info = await channel_info(client, existing)
    if info is None:
        await post_ephemeral(
            client,
            channel,
            speaker,
            f"control channel id `{inline_code(str(existing))}` is set, but slack couldn't read it. "
            "use `/nugget control set #channel` or `/nugget control off`.",
        )
        return
    name = f"#{info.get('name')}" if info.get("name") else existing
    try:
        members = await client.conversations_members(channel=existing, limit=200)
        member_count = len(members.get("members") or [])
        member_line = f"\n• members: {member_count}"
    except Exception:  # noqa: BLE001 - the status still helps
        member_line = ""
    state = ""
    if info.get("is_archived"):
        state = "\n• warning: that channel is archived"
    elif not info.get("is_member"):
        state = "\n• warning: i'm not in that channel"
    await post_ephemeral(
        client,
        channel,
        speaker,
        f"control channel: <#{existing}> ({escape_mrkdwn(name)}){member_line}\n"
        "• replies: Boi, delivered by the bot app\n"
        "• every message there answers without a mention, like a dm"
        f"{state}\n"
        "• `/nugget control off` disables it",
    )
