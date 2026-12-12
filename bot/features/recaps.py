"""Daily recap flow inspired by NovaBot (https://github.com/aelithron/novabot-slack).

A scheduled prompt in a public channel asks the owner how their day went. When
the owner marks it done, the bot links their reply, celebrates it, and optionally
opens a second private recap in a private channel.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from bot import message_stats
from bot.runtime import runtime
from bot.slack_api import error_code, message_text, post, post_ephemeral, react, unreact, update
from bot.utils.text import escape_mrkdwn

logger = logging.getLogger(__name__)

PUBLIC_ACTION = "public_daily_recap"


async def recap_message_count(ts: str) -> str:
    """A small public suffix with the day's message count, when it is available."""
    from bot import message_stats

    try:
        day = message_stats.day_for_ts(ts)
        count = await message_stats.messages_sent_cached(day)
    except Exception:  # noqa: BLE001 - the recap still finishes without this
        logger.debug("could not count recap messages", exc_info=True)
        return ""
    if count < 0:
        return ""
    noun = "message" if count == 1 else "messages"
    return f" · you sent *{count}* {noun} that day"


PRIVATE_ACTION = "private_daily_recap"


def recap_channel_id() -> str | None:
    if runtime.db and runtime.db.kv_get("config:recaps") == "false":
        return None
    val = runtime.db.kv_get("config:recap_channel_id") if runtime.db else None
    if val and val.lower() in {"none", "off", "false", "disabled", "0"}:
        return None
    channel = val or runtime.settings.recap_channel_id
    if not channel or channel.lower() in {"none", "off", "false", "disabled", "0"}:
        return None
    if runtime.db and runtime.db.kv_get(f"config:recaps:{channel}") == "false":
        return None
    return channel


def register(app) -> None:
    app.action(PUBLIC_ACTION)(on_public_done)
    app.action(PRIVATE_ACTION)(on_private_done)


async def post_public_prompt(client, target_channel: str | None = None) -> dict[str, Any] | None:
    channel = target_channel or recap_channel_id()
    if not channel:
        return None
    if runtime.db and runtime.db.kv_get(f"config:recaps:{channel}") == "false":
        return None
    settings = runtime.settings
    owner = settings.owner_user_id
    if not owner:
        return None
    text = f"hi <@{owner}>, daily recap time! how was your day? :3"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":crescent_moon: done!", "emoji": True},
                    "action_id": PUBLIC_ACTION,
                }
            ],
        },
    ]
    result = await post(client, channel, text, blocks=blocks)
    if result:
        await react(client, channel, result["ts"], "zzz")
    return result


async def post_private_prompt(
    client, public_permalink: str | None = None
) -> dict[str, Any] | None:
    settings = runtime.settings
    channel = (
        runtime.db.kv_get("config:recap_private_channel_id") if runtime.db else None
    ) or settings.recap_private_channel_id
    owner = settings.owner_user_id
    if not channel or not owner or channel.lower() in {"none", "off", "false", "disabled", "0"}:
        return None
    if runtime.db and runtime.db.kv_get(f"config:recaps:{channel}") == "false":
        return None
    text = f"<@{owner}>, private recap time! :3"
    if public_permalink:
        text += f"\nwhile you wait, you can look at <{public_permalink}|the public recap>!"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":crescent_moon: done!", "emoji": True},
                    "value": public_permalink or "",
                    "action_id": PRIVATE_ACTION,
                }
            ],
        },
    ]
    result = await post(client, channel, text, blocks=blocks)
    if result:
        await react(client, channel, result["ts"], "zzz")
    return result


async def on_public_done(ack, body, client) -> None:
    await ack()
    if not await _owner_only(body, client):
        return
    channel, ts = _message_ref(body)
    if not channel or not ts:
        return
    try:
        await _finish(client, body, channel, ts, "daily recap")
        await _store_recap(client, channel, ts, "public")
        permalink = await _recap_permalink(client, channel, ts)
        text = (
            f":sparkles: <{permalink}|your recap> is done now!"
            if permalink
            else ":sparkles: your recap is done now!"
        )
        text += await recap_message_count(ts)
        if runtime.settings.recap_ping:
            text += f" <!subteam^{runtime.settings.recap_ping}>"
        await post(client, channel, text)
        await post_private_prompt(client, permalink)
    except Exception:  # noqa: BLE001
        logger.exception("public recap finish failed")
        await _tell(body, client, "couldn't finish the recap. check my logs?")


async def on_private_done(ack, body, client) -> None:
    await ack()
    if not await _owner_only(body, client):
        return
    channel, ts = _message_ref(body)
    if not channel or not ts:
        return
    try:
        await _finish(client, body, channel, ts, "private recap")
        await _store_recap(client, channel, ts, "private")
        permalink = await _recap_permalink(client, channel, ts)
        text = (
            f":sparkles: <{permalink}|your private recap> is done now!"
            if permalink
            else ":sparkles: your private recap is done now!"
        )
        if runtime.settings.recap_private_ping:
            text += f" <!subteam^{runtime.settings.recap_private_ping}>"
        await post(client, channel, text)
    except Exception:  # noqa: BLE001
        logger.exception("private recap finish failed")
        await _tell(body, client, "couldn't finish the private recap. check my logs?")


async def cmd_recap(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    channel = command.get("channel_id")
    settings = runtime.settings
    if not settings.is_admin(user):
        await post_ephemeral(client, channel, user, "only admins can trigger the recap.")
        return
    target = recap_channel_id()
    if not target:
        await post_ephemeral(
            client,
            channel,
            user,
            "recaps are off or no channel is configured. set `RECAP_CHANNEL_ID` or `/nugget config recap_channel <channel>`.",
        )
        return
    result = await post_public_prompt(client, target_channel=target)
    if result:
        await post_ephemeral(client, channel, user, f"recap prompt sent to <#{target}>.")
    else:
        await post_ephemeral(
            client, channel, user, f"couldn't post the recap prompt to <#{target}>; check that i'm in the channel."
        )


async def cmd_journal(ack, command, client) -> None:
    await ack()
    owner = runtime.settings.owner_user_id
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != owner:
        await post_ephemeral(client, channel_id, user_id, "only the owner can read the recap journal.")
        return
    db = runtime.db
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip().lower()
    if text in {"7d", "week", "last7"}:
        rows = db.recap_entries(
            owner, since=(message_stats.today() - timedelta(days=6)).isoformat()
        )
    else:
        day = message_stats.parse_day(text)
        if day is None:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "use `/nugget journal [today|yesterday|YYYY-MM-DD|7d]`.",
            )
            return
        rows = db.recap_entries(owner, day=day.isoformat())
    if not rows:
        await post_ephemeral(client, channel_id, user_id, "no recap entries for that range.")
        return
    lines = []
    for row in rows[:12]:
        body = escape_mrkdwn(" ".join((row.get("text") or "").split())[:1000])
        lines.append(f"*{row['day']}* · {row.get('kind') or 'recap'}\n{body}")
    await post_ephemeral(client, channel_id, user_id, "\n\n".join(lines)[:3900])


async def _owner_only(body: dict[str, Any], client) -> bool:
    user = (body.get("user") or {}).get("id")
    if user and user == runtime.settings.owner_user_id:
        return True
    await _tell(
        body,
        client,
        f"only <@{runtime.settings.owner_user_id}> can complete daily recaps, silly :3",
    )
    return False


async def _finish(client, body: dict[str, Any], channel: str, ts: str, text: str) -> None:
    blocks = [
        block
        for block in ((body.get("message") or {}).get("blocks") or [])
        if block.get("type") != "actions"
    ]
    if not blocks:
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    await update(client, channel, ts, text, blocks=blocks)
    await unreact(client, channel, ts, "zzz")
    await react(client, channel, ts, "sparkles")


async def _recap_reply(client, channel: str, ts: str) -> dict[str, Any] | None:
    owner = runtime.settings.owner_user_id
    try:
        response = await client.conversations_replies(channel=channel, ts=ts)
        messages = response.get("messages") or []
    except Exception as exc:  # noqa: BLE001
        logger.info("could not read recap replies: %s", error_code(exc))
        return None
    return next(
        (
            message
            for message in reversed(messages)
            if message.get("user") == owner
            and message.get("ts")
            and message.get("ts") != ts
        ),
        None,
    )


async def _store_recap(client, channel: str, ts: str, kind: str) -> None:
    db = runtime.db
    owner = runtime.settings.owner_user_id
    if db is None or not owner:
        return
    reply = await _recap_reply(client, channel, ts)
    if not reply:
        return
    text = message_text(reply).strip()
    if not text:
        return
    db.add_recap_entry(
        user_id=owner,
        day=message_stats.day_for_ts(ts).isoformat(),
        text=text,
        kind=kind,
        channel_id=channel,
        message_ts=str(reply.get("ts") or ""),
    )


async def _recap_permalink(client, channel: str, ts: str) -> str | None:
    reply = await _recap_reply(client, channel, ts)
    target = str(reply["ts"]) if reply and reply.get("ts") else ts
    try:
        response = await client.chat_getPermalink(channel=channel, message_ts=target)
        return response.get("permalink")
    except Exception as exc:  # noqa: BLE001
        logger.info("could not build recap permalink: %s", error_code(exc))
        return None


def _message_ref(body: dict[str, Any]) -> tuple[str | None, str | None]:
    channel = (body.get("channel") or {}).get("id") or (body.get("container") or {}).get(
        "channel_id"
    )
    ts = (body.get("message") or {}).get("ts") or (body.get("container") or {}).get("message_ts")
    return channel, ts


async def _tell(body: dict[str, Any], client, text: str) -> None:
    channel = (body.get("channel") or {}).get("id") or (body.get("container") or {}).get(
        "channel_id"
    )
    user = (body.get("user") or {}).get("id")
    if channel and user:
        await post_ephemeral(client, channel, user, text)


__all__ = [
    "cmd_journal",
    "post_private_prompt",
    "post_public_prompt",
    "recap_channel_id",
    "register",
]
