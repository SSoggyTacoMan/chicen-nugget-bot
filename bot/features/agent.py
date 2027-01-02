"""Slack event glue for the AI agent."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from bot import ambient, nonai
from bot.ai.limits import gate_retry_after, user_retry_after
from bot.ai.turns import TURN_FAILED, TURN_FAILED_OPERATOR, run_turn
from bot.boi_delivery import boi_customization, boi_typing
from bot.config import dm_ai_allowed
from bot.features import dm_chats, mutes
from bot.features import control as control_channel
from bot.features.bans import is_banned
from bot.features.feedback import record_answer, record_rating, remove_rating
from bot.features.followup import (
    BOI_RE,
    conversation_lines,
    is_direct_followup,
    looks_like_followup,
)
from bot.features.proactive import is_quiet_now, note_proactive, proactive_available
from bot.features.progress import ProgressReporter, progress_enabled
from bot.features.stop import maybe_stop_turn
from bot.identity import assistant_name
from bot.slack_stream import ReplySurface, stream_enabled
from bot.runtime import runtime
from bot.slack_api import (
    attached_files_note,
    channel_info,
    fetch_slack_images,
    message_text,
    post,
    post_ephemeral,
    react,
    transcribe_slack_audio,
    unreact,
    user_info,
)
from bot.utils.text import (
    redact_error,
    MAX_SLACK_TEXT,
    asks_for_silence,
    asks_to_be_left_alone,
    asks_to_come_back,
    chat_chunks,
    chunk_options,
    disarm_broadcasts,
    display_name,
    escape_mrkdwn,
    format_mrkdwn,
    has_owner_signature,
    incoming_text,
    is_ignored_message,
)

logger = logging.getLogger(__name__)

# channel_id -> monotonic time of the last unprompted reply, so the gate saying
# yes five times in a row doesn't turn into five replies in a row.
_last_ambient: dict[str, float] = {}
# (channel, thread_ts) -> monotonic time of the last unprompted thread reply, so
# a busy thread can't turn into a monologue.
_last_thread: dict[tuple[str, str], float] = {}
# (channel, thread_ts) -> monotonic time of the last UNSUBSCRIBE gag, so a
# thread can't turn into a resubscribe loop.
_last_unsubscribe: dict[tuple[str, str], float] = {}
_UNSUBSCRIBE_COOLDOWN = 15.0
_UNSUBSCRIBE_WORDS = {"unsubscribe", "unsub"}
_REACTION_COOLDOWN = 30.0
_last_reaction: dict[tuple[str, str, str, str], float] = {}
# Default for a cooldown map miss. `time.monotonic()` counts from boot, so on a
# freshly started host 0.0 would look like "just replied" and silence the first
# follow-up, reaction or ambient reply for the whole cooldown window.
_NEVER = float("-inf")
# user_id -> monotonic time they were last told that DMs aren't open to them.
_closed_dm_notice: dict[str, float] = {}
_CLOSED_DM_INTERVAL = 86400.0
_NAME_TTL = 6 * 3600.0
_NAME_CACHE_MAX = 2000
_NAME_ADDRESS = (
    re.compile(r"^\s*(?:(?:hey|yo|hi|ok|okay|so|alright)\s*)?(?:chicen\s+nugget|chicen|nugget)\b", re.IGNORECASE),
    re.compile(r"\b(?:chicen\s+nugget|chicen)\b", re.IGNORECASE),
    re.compile(r"\bnugget\s*[,?!:]", re.IGNORECASE),
)
_names: dict[str, tuple[float, str]] = {}


def _prune_tracking() -> None:
    """Bound the in-memory cooldown/name maps.

    These are keyed by channel, thread or message, so a long-running bot would
    otherwise grow them without limit. Pruning only kicks in once a map is
    large enough to matter, keeping the common path allocation-free.
    """
    now = time.monotonic()
    for mapping, ttl, cap in (
        (_last_reaction, _REACTION_COOLDOWN * 4, 1000),
        (_last_ambient, 3600.0, 500),
        (_last_thread, 3600.0, 500),
        (_last_unsubscribe, 60.0, 500),
        (_closed_dm_notice, _CLOSED_DM_INTERVAL, 1000),
    ):
        if len(mapping) <= cap:
            continue
        cutoff = now - ttl
        for key, stamp in list(mapping.items()):
            if stamp < cutoff:
                mapping.pop(key, None)
    if len(_names) > _NAME_CACHE_MAX:
        cutoff = now - _NAME_TTL
        for key, (stamp, _value) in list(_names.items()):
            if stamp < cutoff:
                _names.pop(key, None)


async def _post_chunks(
    client,
    channel: str,
    text: str,
    *,
    thread_ts: str | None = None,
    discreet: bool = False,
) -> list[str]:
    """Post a reply in fragments and return the ts of each posted message."""
    settings = runtime.settings
    max_fragments, delay = chunk_options(settings)
    # Block Kit sections cap at 3000 chars, so keep the block body under it.
    limit = 2900 if discreet else MAX_SLACK_TEXT
    preview = None
    if discreet:
        preview = (
            getattr(settings, "secret_preview_text", dm_chats.SECRET_REPLY_PREVIEW)
            or dm_chats.SECRET_REPLY_PREVIEW
        )
    chunks = chat_chunks(
        disarm_broadcasts(format_mrkdwn(text)),
        max_fragments=max_fragments,
        limit=limit,
    )
    display = await boi_customization(client)
    sent: list[str] = []
    for index, chunk in enumerate(chunks):
        response = await post(
            client,
            channel,
            chunk,
            thread_ts=thread_ts,
            notification_text=preview,
            username=display.get("username"),
            icon_url=display.get("icon_url"),
        )
        if response is None and display:
            # Slack occasionally rejects a customized payload (for example in
            # an IM). Deliver the answer as the bot app rather than losing it.
            response = await post(
                client,
                channel,
                chunk,
                thread_ts=thread_ts,
                notification_text=preview,
            )
        ts = response.get("ts") if isinstance(response, dict) else None
        if ts:
            sent.append(str(ts))
        if index + 1 < len(chunks) and delay > 0:
            await asyncio.sleep(delay)
    return sent


async def _respect_optout(event: dict[str, Any], client) -> bool:
    """True when the sender opted out and this event should be dropped.

    A standing "leave me alone" is stored in sqlite, so it survives restarts and
    silences DMs, mentions, thread follow-ups and ambient replies. The only way
    back is an explicit unmute: `/nugget unmute`, or "unmute" / "come back" in a
    message.
    """
    db = runtime.db
    user_id = event.get("user")
    if db is None or not user_id or not db.is_opted_out(user_id):
        return False
    text = event.get("text") or ""
    if not asks_to_come_back(text):
        return True
    db.opt_in(user_id)
    logger.info("opt-out cleared for %s", user_id)
    channel = event.get("channel")
    if channel:
        await post(
            client,
            channel,
            "back. i'll stay out of the way unless you ask.",
            thread_ts=event.get("thread_ts"),
        )
    return True


async def _note_silence(
    *,
    user_id: str,
    text: str,
    is_dm: bool,
    channel: str | None,
    thread_ts: str | None,
    client,
) -> None:
    """Persist a standing request to be left alone, without pestering them."""
    if not asks_to_be_left_alone(text) or runtime.db is None:
        return
    runtime.db.opt_out(user_id, source="asked")
    logger.info("standing opt-out recorded for %s", user_id)
    if is_dm and channel:
        await post(
            client,
            channel,
            "ok. i'll leave you alone. `/nugget unmute` when you want me back.",
            thread_ts=thread_ts,
        )


async def on_message(event: dict[str, Any], client) -> None:
    _prune_tracking()
    subtype = event.get("subtype")
    if (subtype and subtype != "file_share") or event.get("bot_id"):
        return
    if has_owner_signature(event.get("text") or "") and event.get("user") in {
        runtime.settings.owner_user_id,
        runtime.user_id,
    }:
        # Only the owner's own native posts echo our signature; anyone else
        # including it is trying to suppress a reply.
        return
    if is_ignored_message(event.get("text") or ""):
        return
    from bot.features.snippets import is_snippet_trigger

    if is_snippet_trigger(event.get("text") or ""):
        # The snippets listener owns ?name; don't let a thread follow-up or
        # ambient turn turn it into a second answer.
        return
    user_id = event.get("user")
    if not user_id or user_id == runtime.bot_user_id or (runtime.user_id and user_id == runtime.user_id):
        return
    if is_banned(user_id):
        return

    if await _respect_optout(event, client):
        return

    channel_type = event.get("channel_type")
    if (
        channel_type in {"channel", "group"}
        and not control_channel.is_control_channel(event.get("channel"))
        and mutes.is_muted(runtime.db, event.get("channel"), event.get("thread_ts"))
    ):
        # A real @mention is owned by on_app_mention, which clears the mute and
        # answers. Everything else in a quiet place stays quiet.
        logger.debug(
            "ignored a message in muted %s/%s",
            event.get("channel"),
            event.get("thread_ts") or "root",
        )
        return
    if channel_type == "im":
        await _handle_dm(event, client)
        return
    if channel_type in {"channel", "group"} and control_channel.is_control_channel(
        event.get("channel")
    ):
        await _handle_control_message(event, client)
        return
    if channel_type == "mpim":
        if await maybe_stop_turn(event, client):
            return
        await _handle_mpim(event, client)
        return
    if channel_type in {"channel", "group"}:
        if await maybe_stop_turn(event, client):
            return
        if await _handle_unsubscribe(event, client):
            return
        if await _handle_named_mention(event, client):
            return
        # Each follow-up path is independent: one failing must not starve the
        # others (the outer gather only isolates whole listeners).
        for step in (_handle_thread_continuation, _maybe_ambient):
            try:
                await step(event, client)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("%s failed", step.__name__)


async def on_app_mention(event: dict[str, Any], client) -> None:
    subtype = event.get("subtype")
    if (subtype and subtype != "file_share") or event.get("bot_id"):
        return
    if has_owner_signature(event.get("text") or "") and event.get("user") in {
        runtime.settings.owner_user_id,
        runtime.user_id,
    }:
        return
    if is_ignored_message(event.get("text") or ""):
        return
    user_id = event.get("user")
    if not user_id or user_id == runtime.bot_user_id or (runtime.user_id and user_id == runtime.user_id):
        return
    if is_banned(user_id):
        return
    if control_channel.is_control_channel(event.get("channel")):
        # The control channel is answered by every-message handling, not the
        # app_mention path, so a single message never gets two replies.
        return
    channel = event.get("channel") or ""
    if await _respect_optout(event, client):
        return
    # DM mentions are handled by the message event.
    if channel.startswith("D"):
        return
    if not _ai_allowed(event):
        return
    if await maybe_stop_turn(event, client):
        return
    thread_ts = event.get("thread_ts")
    if mutes.is_muted(runtime.db, channel, thread_ts):
        # Only a real @mention wakes a quiet channel or thread.
        if mutes.unmute(runtime.db, channel, thread_ts):
            logger.info(
                "unmuted %s after an @mention",
                thread_ts or channel,
            )
    images = await fetch_slack_images(
        event,
        runtime.settings.slack_bot_token,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    voice_transcripts = await transcribe_slack_audio(
        event,
        runtime.settings.slack_bot_token,
        runtime.settings,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    text = incoming_text(
        message_text(event),
        bot_user_id=runtime.bot_user_id,
        assistant_user_id=runtime.user_id or "",
    )
    if voice_transcripts:
        voice_block = "\n".join(voice_transcripts)
        text = (
            f"{text}\n\n[Voice message]: {voice_block}".strip()
            if text
            else f"[Voice message]: {voice_block}"
        )
    if not text and images:
        text = "What is in this image?"
    await _handle_channel(
        event,
        client,
        text=text,
        trigger="mpim_mention" if event.get("channel_type") == "mpim" else "mention",
        images=images,
        context=await _mention_context(event, client),
    )


async def on_reaction_added(event: dict[str, Any], client) -> None:
    """Small reaction shortcuts: 🔍 research, 🧵 summarize, 📌 pin."""
    _prune_tracking()
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    reaction = str(event.get("reaction") or "").lower().strip()
    if reaction not in {"mag", "thread", "pushpin", "thumbsup", "+1", "thumbsdown", "-1"}:
        return
    channel = item.get("channel") or ""
    ts = item.get("ts") or ""
    user_id = event.get("user") or ""
    item_user = event.get("item_user") or ""
    if not channel or not ts or not user_id:
        return
    if user_id in {runtime.bot_user_id, runtime.user_id} or is_banned(user_id):
        return
    if reaction in {"thumbsup", "+1", "thumbsdown", "-1"}:
        # Ratings are only meaningful on an answer produced by either identity.
        if item_user not in {runtime.bot_user_id, runtime.user_id}:
            return
        rating = 1 if reaction in {"thumbsup", "+1"} else -1
        record_rating(
            runtime.db,
            message_ts=ts,
            channel_id=channel,
            thread_ts=None,
            user_id=user_id,
            rating=rating,
        )
        logger.info("feedback %s on %s/%s from %s", rating, channel, ts, user_id)
        return
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return
    if item_user in {runtime.bot_user_id, runtime.user_id}:
        return
    is_dm = channel.startswith("D")
    if is_dm:
        allowed = user_id == runtime.settings.owner_user_id or (
            runtime.settings.ai_allow_admins and runtime.settings.is_admin(user_id)
        )
        if not allowed:
            return
    elif not runtime.settings.ai_allowed(channel):
        return
    if reaction == "pushpin":
        if not (
            user_id == runtime.settings.owner_user_id
            or runtime.settings.is_admin(user_id)
        ):
            return
        try:
            await client.pins_add(channel=channel, timestamp=ts)
        except Exception as exc:  # noqa: BLE001
            logger.info("could not pin %s/%s: %s", channel, ts, redact_error(str(exc), 160))
            return
        await react(client, channel, ts, "white_check_mark")
        return
    if runtime.agent is None or not runtime.settings.ai_enabled:
        return
    if user_retry_after(user_id):
        return

    now = time.monotonic()
    key = (channel, ts, reaction, user_id)
    if now - _last_reaction.get(key, _NEVER) < _REACTION_COOLDOWN:
        return
    _last_reaction[key] = now

    text, root_ts = await _reaction_message(client, channel, ts)
    if not text:
        return

    if reaction == "mag":
        prompt = (
            "someone reacted with a magnifying glass, meaning: research this message "
            "and reply with the useful answer. keep it short.\n\n" + text
        )
    else:
        prompt = (
            "someone reacted with a thread emoji, meaning: summarize this whole "
            "thread with `summarize_thread` (it paginates long threads, so read "
            "all of it), then reply in a few lines.\n\n" + text
        )
    secret = None
    if is_dm:
        resolved = dm_chats.chat_for_thread(user_id, root_ts)
        if resolved is not None:
            conversation, secret = resolved
        else:
            conversation = f"dm:{user_id}"
    else:
        conversation = await dm_chats.conversation_for_channel(client, channel, root_ts)
    discreet = bool(
        secret is not None
        and getattr(runtime.settings, "secret_chat_discreet", True)
    )
    turn_meta: dict[str, Any] = {}
    progress = ProgressReporter(
        client,
        channel,
        root_ts,
        enabled=secret is None and progress_enabled(runtime.settings, runtime.db, "reaction"),
    )
    progress.start()
    try:
        try:
            async with boi_typing(channel, root_ts), runtime.lock(conversation):
                answer = await run_turn(
                    conversation,
                    runtime.agent.reply(
                        conversation=conversation,
                        user_id=user_id,
                        text=prompt[:6000],
                        channel_id=channel,
                        thread_ts=root_ts,
                        is_dm=is_dm,
                        trigger="reaction",
                        client=client,
                        secret=secret,
                        public_veto=not is_dm,
                        safety_review=not is_dm,
                        message_ts=ts,
                        progress=progress,
                        meta=turn_meta,
                    ),
                    user_id=user_id,
                    channel_id=channel,
                    thread_ts=root_ts,
                )
        except asyncio.CancelledError:
            logger.info("reaction turn cancelled in %s", conversation)
            if secret is None:
                try:
                    await post(client, channel, "_stopped._", thread_ts=root_ts)
                except Exception:  # noqa: BLE001
                    pass
            return
        if not answer or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}:
            return
        sent = await _post_chunks(
            client,
            channel,
            answer,
            thread_ts=root_ts,
            discreet=discreet,
        )
        if secret is not None:
            for posted_ts in sent:
                secret.note_bot_message(posted_ts)
        elif sent:
            record_answer(
                runtime.db,
                message_ts=sent[0],
                channel_id=channel,
                thread_ts=root_ts,
                meta=turn_meta,
            )
        if not is_dm and runtime.db:
            runtime.db.mark_thread(channel, root_ts, owner="bot")
    except Exception:
        logger.exception("reaction agent turn failed")
    finally:
        await progress.finish()


async def on_reaction_removed(event: dict[str, Any], client) -> None:
    """Clear a feedback rating when someone removes their 👍/👎."""
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    reaction = str(event.get("reaction") or "").lower().strip()
    if reaction not in {"thumbsup", "+1", "thumbsdown", "-1"}:
        return
    user_id = event.get("user") or ""
    item_user = event.get("item_user") or ""
    if not user_id or user_id in {runtime.bot_user_id, runtime.user_id} or is_banned(user_id):
        return
    if item_user not in {runtime.bot_user_id, runtime.user_id}:
        return
    remove_rating(
        runtime.db,
        message_ts=str(item.get("ts") or ""),
        user_id=str(user_id),
    )


async def _reaction_message(
    client, channel: str, ts: str
) -> tuple[str, str]:
    """Return (text, thread root) for the message behind a reaction."""
    for call in (
        lambda: client.conversations_history(
            channel=channel, latest=ts, inclusive=True, limit=1
        ),
        lambda: client.conversations_replies(channel=channel, ts=ts, limit=1),
    ):
        try:
            response = await call()
        except Exception:
            logger.debug("could not read the reacted message", exc_info=True)
            continue
        messages = response.get("messages") or []
        if not messages:
            continue
        message = messages[0]
        text = message_text(message).strip()
        if not text:
            continue
        return text, message.get("thread_ts") or message.get("ts") or ts
    return "", ts


async def _handle_control_message(event: dict[str, Any], client) -> None:
    """Answer every message in the private control channel like a DM."""
    settings = runtime.settings
    user_id = event.get("user")
    channel = event.get("channel") or ""
    if not user_id or not channel:
        return
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return
    if not dm_ai_allowed(settings, user_id):
        logger.info("ignored control channel message from non-admin %s", user_id)
        return
    if await maybe_stop_turn(event, client, addressed_room=True):
        return
    if runtime.agent is None or not settings.ai_enabled:
        return

    cookie = getattr(settings, "slack_user_cookie", None)
    images = await fetch_slack_images(
        event, settings.slack_bot_token, cookie=cookie
    )
    voice_transcripts = await transcribe_slack_audio(
        event, settings.slack_bot_token, settings, cookie=cookie
    )
    # Answer in a thread under the message, like channels do. A top-level
    # message starts its own thread; a message already in a thread stays there.
    thread_ts = event.get("thread_ts") or event.get("ts")
    text = message_text(event).strip()
    if voice_transcripts:
        voice_block = "\n".join(voice_transcripts)
        text = (
            f"{text}\n\n[Voice message]: {voice_block}".strip()
            if text
            else f"[Voice message]: {voice_block}"
        )
    files_note = attached_files_note(event)
    if files_note:
        text = f"{text}\n\n{files_note}".strip()
    if not text and not images:
        return
    if not text and images:
        text = "Describe or look at this image."
    elif files_note and text == files_note:
        text = f"{files_note}\nthey sent a file with no message. you cannot open slack file attachments inline, so say that in one line and ask what they want from it."
    if asks_for_silence(text) or is_ignored_message(text):
        await _note_silence(
            user_id=user_id,
            text=text,
            is_dm=True,
            channel=channel,
            thread_ts=thread_ts,
            client=client,
        )
        return
    retry = user_retry_after(user_id)
    if retry:
        await post(
            client,
            channel,
            f"slow down a lil, try again in {retry}s :3",
            thread_ts=thread_ts,
        )
        return

    conversation = f"control:{channel}"
    message_ts = event.get("ts")
    progress = ProgressReporter(
        client,
        channel,
        thread_ts,
        enabled=progress_enabled(settings, runtime.db, "dm"),
    )
    progress.start()
    turn_meta: dict[str, Any] = {}
    answer = ""
    try:
        try:
            async with boi_typing(channel, thread_ts), runtime.lock(conversation):
                answer = await run_turn(
                    conversation,
                    runtime.agent.reply(
                        conversation=conversation,
                        user_id=user_id,
                        text=text,
                        channel_id=channel,
                        thread_ts=thread_ts,
                        is_dm=True,
                        trigger="dm",
                        images=images,
                        public_veto=False,
                        safety_review=False,
                        client=client,
                        message_ts=message_ts,
                        progress=progress,
                        meta=turn_meta,
                    ),
                    user_id=user_id,
                    channel_id=channel,
                    thread_ts=thread_ts,
                )
        except asyncio.CancelledError:
            logger.info("control channel turn cancelled in %s", conversation)
            return
        except Exception:
            logger.exception("control channel agent turn failed")
            answer = TURN_FAILED_OPERATOR
    finally:
        await progress.finish()
    if not answer or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}:
        return
    sent = await _post_chunks(client, channel, answer, thread_ts=thread_ts)
    if sent:
        record_answer(
            runtime.db,
            message_ts=sent[0],
            channel_id=channel,
            thread_ts=thread_ts,
            meta=turn_meta,
        )
    else:
        logger.warning("control channel reply was not delivered to %s", channel)


async def _explain_closed_dm(channel: str, user_id: str, client) -> None:
    """Tell someone once a day that DMs aren't open, instead of ignoring them."""
    now = time.monotonic()
    if now - _closed_dm_notice.get(user_id, _NEVER) < _CLOSED_DM_INTERVAL:
        return
    _closed_dm_notice[user_id] = now
    sent = await post(
        client,
        channel,
        "i only chat in dms with the owner and admins. @mention me in a channel "
        "i'm in and i'll answer there. `/nugget help` works anywhere.",
    )
    if sent is None:
        _closed_dm_notice.pop(user_id, None)


async def _handle_dm(event: dict[str, Any], client) -> None:
    settings = runtime.settings
    user_id = event["user"]
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return
    if not dm_ai_allowed(settings, user_id):
        logger.info("ignored AI dm from non-admin %s", user_id)
        if not asks_for_silence(event.get("text") or ""):
            await _explain_closed_dm(event["channel"], user_id, client)
        return
    if await maybe_stop_turn(event, client, addressed_room=True):
        return
    if runtime.agent is None or not settings.ai_enabled:
        await post(
            client,
            event["channel"],
            "my ai brain isn't configured. add `AI_API_KEY` (and optionally `AI_BASE_URL` / `AI_MODEL`) "
            "to my .env and restart me.",
        )
        return

    cookie = getattr(settings, "slack_user_cookie", None)
    images = await fetch_slack_images(
        event, settings.slack_bot_token, cookie=cookie
    )
    voice_transcripts = await transcribe_slack_audio(
        event, settings.slack_bot_token, settings, cookie=cookie
    )
    text = message_text(event).strip()
    if voice_transcripts:
        voice_block = "\n".join(voice_transcripts)
        text = (
            f"{text}\n\n[Voice message]: {voice_block}".strip()
            if text
            else f"[Voice message]: {voice_block}"
        )
    files_note = attached_files_note(event)
    if files_note:
        text = f"{text}\n\n{files_note}".strip()
    if not text and not images:
        return
    if not text and images:
        text = "Describe or look at this image."
    elif files_note and text == files_note:
        text = f"{files_note}\nthey sent a file with no message. you cannot open slack file attachments inline, so say that in one line and ask what they want from it."
    intent = dm_chats.secret_intent(text)
    if intent is not None:
        action, title = intent
        if action == "start":
            await dm_chats.start_secret_chat(
                client,
                event["channel"],
                user_id,
                title,
                root_ts=event.get("thread_ts") or event.get("ts"),
            )
        elif not await dm_chats.end_active_secret(
            client, event["channel"], user_id, burn=action == "burn"
        ):
            await post(client, event["channel"], "no secret chat is active.")
        return
    if asks_for_silence(text) or is_ignored_message(text):
        await _note_silence(
            user_id=user_id,
            text=text,
            is_dm=True,
            channel=event.get("channel"),
            thread_ts=event.get("thread_ts"),
            client=client,
        )
        return
    retry = user_retry_after(user_id)
    if retry:
        await post(
            client,
            event["channel"],
            f"slow down a lil, try again in {retry}s :3",
            thread_ts=event.get("thread_ts"),
        )
        return
    message_ts = event.get("ts")
    route = await dm_chats.route_dm(event)
    if route is not None:
        conversation = route.conversation
        reply_thread_ts = route.thread_ts
        secret = route.secret
        if route.text:
            text = route.text
    else:
        conversation = f"dm:{user_id}"
        reply_thread_ts = event.get("thread_ts") or None
        secret = None
    discreet = bool(
        secret is not None and getattr(settings, "secret_chat_discreet", True)
    )
    if secret is not None and route is not None and route.redirected:
        # The message was typed in the main DM but belongs in the secret
        # thread. Slack cannot move it, so quote it there for a complete read.
        await dm_chats.quote_into_thread(
            client, event["channel"], reply_thread_ts, route.text
        )
    if (
        route is not None
        and route.redirected
        and route.chat_ts
        and dm_chats.should_nudge(user_id, route.chat_ts)
    ):
        nudge = (
            "answered in your 🔒 secret thread ↑ - nothing is saved."
            if secret is not None
            else f"answered in *{escape_mrkdwn(str(route.title or 'that chat'))}*'s thread ↑ - "
            "`/nugget chat new` starts a new one."
        )
        await post_ephemeral(client, event["channel"], user_id, nudge)
    if message_ts:
        await react(client, event["channel"], message_ts, "eyes")
    turn_meta: dict[str, Any] = {}
    surface = ReplySurface(
        client,
        event["channel"],
        reply_thread_ts,
        enabled=stream_enabled(
            runtime.db,
            settings,
            user_id=user_id,
            trigger="dm",
            secret=secret,
            thread_ts=reply_thread_ts,
        ),
        recipient_team_id=runtime.team_id,
        recipient_user_id=user_id,
    )
    streamed = await surface.start()
    progress = surface if streamed else ProgressReporter(
        client,
        event["channel"],
        reply_thread_ts,
        enabled=secret is None and progress_enabled(settings, runtime.db, "dm"),
    )
    if not streamed:
        progress.start()
    # A stream is finished with the answer in it, so nothing may finish it before
    # that: an early finish() deletes the placeholder and reports it delivered.
    try:
        async with boi_typing(
            event["channel"], reply_thread_ts
        ), runtime.lock(conversation):
            try:
                answer = await run_turn(
                    conversation,
                    runtime.agent.reply(
                        conversation=conversation,
                        user_id=user_id,
                        text=text,
                        channel_id=event.get("channel"),
                        thread_ts=reply_thread_ts,
                        is_dm=True,
                        trigger="dm",
                        images=images,
                        secret=secret,
                        message_ts=message_ts,
                        progress=progress,
                        meta=turn_meta,
                    ),
                    user_id=user_id,
                    channel_id=event.get("channel") or "",
                    thread_ts=reply_thread_ts,
                )
            except asyncio.CancelledError:
                logger.info("dm turn cancelled in %s", conversation)
                if secret is None:
                    try:
                        await post(
                            client,
                            event["channel"],
                            "_stopped._",
                            thread_ts=reply_thread_ts,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return
            except Exception:
                logger.exception("dm agent turn failed")
                answer = TURN_FAILED_OPERATOR
        if not answer or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}:
            return
        sent: list[str] = []
        if streamed:
            delivered = await progress.finish(answer)
            sent = [surface.ts] if delivered and surface.ts else []
            if not delivered:
                sent = await _post_chunks(
                    client,
                    event["channel"],
                    answer,
                    thread_ts=reply_thread_ts,
                    discreet=discreet,
                )
        else:
            await progress.finish()
            sent = await _post_chunks(
                client,
                event["channel"],
                answer,
                thread_ts=reply_thread_ts,
                discreet=discreet,
            )
        if secret is not None:
            for ts in sent:
                secret.note_bot_message(ts)
        elif sent:
            record_answer(
                runtime.db,
                message_ts=sent[0],
                channel_id=event["channel"] or "",
                thread_ts=reply_thread_ts,
                meta=turn_meta,
            )
    finally:
        await progress.finish()
        if message_ts and turn_meta.get("reaction") != "eyes":
            await unreact(client, event["channel"], message_ts, "eyes")


def _ai_allowed(event: dict[str, Any]) -> bool:
    """Group DMs are direct-ish spaces, so don't require an AI_CHANNELS entry."""
    if event.get("channel_type") == "mpim":
        return True
    return runtime.settings.ai_allowed(event.get("channel") or "")


async def _handle_mpim(event: dict[str, Any], client) -> None:
    """Group DMs: mentions and bot-owned thread followups only, never ambient."""
    channel = event.get("channel") or ""
    text = (event.get("text") or "").strip()
    if not channel or not text:
        return
    if runtime.bot_user_id and f"<@{runtime.bot_user_id}>" in text:
        return  # app_mention owns this one
    if runtime.user_id and f"<@{runtime.user_id}>" in text:
        return  # Boi owns this one
    thread_ts = event.get("thread_ts")
    if not thread_ts or runtime.db is None:
        return
    if not runtime.db.is_thread(channel, thread_ts, owner="bot"):
        return
    if runtime.db.kv_get("config:thread_followups") == "false":
        return
    await _handle_thread_continuation(event, client)


def _is_unsubscribe(text: str | None) -> bool:
    cleaned = " ".join((text or "").split()).strip("!.?,;:")
    return cleaned.lower() in _UNSUBSCRIBE_WORDS


def _looks_named(text: str) -> bool:
    """True when a channel message addresses the bot by name instead of @."""
    if not text:
        return False
    return any(pattern.search(text) for pattern in _NAME_ADDRESS)


async def _handle_named_mention(event: dict[str, Any], client) -> bool:
    """Treat "hey nugget" like a real mention, without requiring the @."""
    channel = event.get("channel") or ""
    text = (event.get("text") or "").strip()
    if not channel or not text or not runtime.settings.ai_allowed(channel):
        return False
    if runtime.bot_user_id and f"<@{runtime.bot_user_id}>" in text:
        return False  # app_mention owns this one
    if runtime.user_id and f"<@{runtime.user_id}>" in text:
        return False  # the user gateway owns this one
    if not _looks_named(text):
        return False

    images = await fetch_slack_images(
        event,
        runtime.settings.slack_bot_token,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    voice_transcripts = await transcribe_slack_audio(
        event,
        runtime.settings.slack_bot_token,
        runtime.settings,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    clean_text = incoming_text(
        message_text(event),
        bot_user_id=runtime.bot_user_id,
        assistant_user_id=runtime.user_id or "",
    )
    if voice_transcripts:
        voice_block = "\n".join(voice_transcripts)
        clean_text = (
            f"{clean_text}\n\n[Voice message]: {voice_block}".strip()
            if clean_text
            else f"[Voice message]: {voice_block}"
        )
    if not clean_text and images:
        clean_text = "What is in this image?"

    await _handle_channel(
        event,
        client,
        text=clean_text,
        trigger="named",
        images=images,
        context=await _mention_context(event, client),
    )
    # Recognized as addressed to the bot even if the model chose [NO_REPLY],
    # so don't let ambient or thread logic answer the same message again.
    return True


async def _handle_unsubscribe(event: dict[str, Any], client) -> bool:
    """Do the gleeb-glorb bit: a bare UNSUBSCRIBE in a thread gets RESUBSCRIBE.

    By default it follows the ambient whitelist so it never nags channels that
    didn't opt in; `config:unsubscribe_gag` switches it on or off on its own.
    It posts under `config:nonai_identity` (the bot app unless set to Boi).
    """
    channel = event.get("channel")
    thread_ts = event.get("thread_ts")
    ts = event.get("ts")
    user_id = event.get("user")
    if not channel or not thread_ts or not ts or thread_ts == ts or not user_id:
        return False
    if not _is_unsubscribe(event.get("text")):
        return False
    if not nonai.gag_allowed(runtime.settings, runtime.db, channel):
        return False

    key = (channel, thread_ts)
    now = time.monotonic()
    if now - _last_unsubscribe.get(key, _NEVER) < _UNSUBSCRIBE_COOLDOWN:
        return True
    _last_unsubscribe[key] = now
    await nonai.post_canned(
        client,
        channel,
        f'<@{user_id}> RESUBSCRIBE _(use "turn off notifications for replies" instead)_ '
        "<https://unsub.hack.club/|See how>",
        thread_ts=thread_ts,
    )
    return True


async def _handle_thread_continuation(event: dict[str, Any], client) -> None:
    channel = event.get("channel")
    thread_ts = event.get("thread_ts")
    user_id = event.get("user")
    if not channel or not thread_ts or not user_id:
        return
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return
    if mutes.is_muted(runtime.db, channel, thread_ts):
        return
    if not _ai_allowed(event):
        return
    if not runtime.db.is_thread(channel, thread_ts, owner="bot"):
        return
    if runtime.db.kv_get("config:thread_followups") == "false":
        return
    text = (event.get("text") or "").strip()
    if not text:
        return
    if f"<@{runtime.bot_user_id}>" in text:
        return  # app_mention owns this one
    if runtime.user_id and f"<@{runtime.user_id}>" in text:
        return  # user gateway owns this one
    if gate_retry_after(user_id):
        return
    if len(text) < 4:
        return

    images = await fetch_slack_images(
        event,
        runtime.settings.slack_bot_token,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    voice_transcripts = await transcribe_slack_audio(
        event,
        runtime.settings.slack_bot_token,
        runtime.settings,
        cookie=getattr(runtime.settings, "slack_user_cookie", None),
    )
    if voice_transcripts:
        voice_block = "\n".join(voice_transcripts)
        text = f"{text}\n\n[Voice message]: {voice_block}".strip()

    prefix = "mpim" if event.get("channel_type") == "mpim" else "ch"
    rows = runtime.db.history(f"{prefix}:{channel}:{thread_ts}", 8)
    bot_last = bool(rows and rows[-1].get("role") == "assistant")
    recent = await _recent_lines(client, rows)
    thread_recent, thread_bot_last = await _thread_context(
        client,
        channel,
        thread_ts,
        event.get("ts"),
        runtime.bot_user_id or "",
    )
    if thread_recent:
        recent = thread_recent
        bot_last = thread_bot_last

    bot_names = {runtime.settings.bot_name.lower(), "nugget", "chicen", "chicennugget"}
    text_lower = text.lower()
    explicitly_named = any(re.search(rf"\b{re.escape(name)}\b", text_lower) for name in bot_names if name)
    if BOI_RE.search(text):
        return  # addressed to boi by name; the user gateway owns it
    if (
        not bot_last
        and not explicitly_named
        and runtime.db.is_thread(channel, thread_ts, owner="user")
    ):
        # boi spoke last in a thread both identities joined, so the follow-up
        # belongs to it instead of doubling up.
        return
    human_users = {
        r.get("user_id") for r in rows if r.get("role") == "user" and r.get("user_id")
    }
    followup_to_bot = is_direct_followup(
        text=text, bot_last=bot_last, humans=len(human_users)
    )
    # A statement is not an invitation. "i have 61 hours and can't do shit"
    # should not turn into an unprompted coaching question.
    if not looks_like_followup(
        text=text,
        bot_last=bot_last,
        humans=len(human_users),
        has_images=bool(images),
        named=explicitly_named,
    ):
        return

    jev_hint = ""
    if followup_to_bot:
        jev_hint = "you spoke last in this thread; this reads as a direct follow-up"
    elif runtime.gate is not None and runtime.settings.ai_gate_enabled:
        user_name = await _user_name(client, user_id)
        channel_name = await _channel_name(client, channel)
        decision = await runtime.gate.decide(
            text=text,
            channel_name=channel_name,
            user_name=user_name,
            user_id=user_id,
            recent=recent,
            bot_last=bot_last,
        )
        if not decision.reply:
            logger.debug(
                "gate suppressed thread continuation for %s in %s: %s",
                user_id,
                channel,
                decision.kind,
            )
            return
        jev_hint = decision.hint()

    cooldown = runtime.settings.ai_thread_cooldown
    key = (channel, thread_ts)
    if (
        isinstance(cooldown, (int, float))
        and cooldown > 0
        and not explicitly_named
        and time.monotonic() - _last_thread.get(key, _NEVER) < cooldown
    ):
        logger.debug("thread followup cooldown in %s (%ss)", channel, cooldown)
        return

    posted = await _handle_channel(
        event,
        client,
        text=text,
        thread_ts=thread_ts,
        trigger="thread_followup",
        jev=jev_hint,
        images=images,
        context="\n".join(thread_recent[-4:]),
    )
    if posted:
        _last_thread[key] = time.monotonic()


async def _recent_lines(client, rows: list[dict[str, Any]]) -> list[str]:
    """Format prior turns for the gate so it can tell who is talking to whom."""
    lines: list[str] = []
    for row in rows[-6:]:
        text = " ".join((row.get("text") or "").split())
        if not text:
            continue
        if row.get("role") == "assistant":
            lines.append(f"you: {text[:200]}")
        else:
            uid = row.get("user_id") or ""
            name = await _user_name(client, uid) if uid else "someone"
            lines.append(f"{name}: {text[:200]}")
    return lines


async def _thread_context(
    client,
    channel: str,
    thread_ts: str,
    current_ts: str | None,
    bot_user_id: str,
) -> tuple[list[str], bool]:
    """Real thread lines, including humans the bot never stored in sqlite."""
    lines, _humans, bot_last = await conversation_lines(
        client,
        channel,
        thread_ts=thread_ts,
        current_ts=current_ts,
        agent_user_id=bot_user_id,
        agent_name=assistant_name(runtime.settings, runtime.db),
        limit=20,
        keep=8,
        name_of=lambda uid: _user_name(client, uid),
    )
    return lines, bot_last


async def _channel_context(
    client, channel: str, current_ts: str | None, bot_user_id: str
) -> tuple[list[str], bool]:
    """Recent channel lines and whether the bot spoke last, for ambient Jev."""
    lines, _humans, bot_last = await conversation_lines(
        client,
        channel,
        current_ts=current_ts,
        agent_user_id=bot_user_id,
        agent_name=assistant_name(runtime.settings, runtime.db),
        limit=20,
        keep=6,
        name_of=lambda uid: _user_name(client, uid),
    )
    return lines, bot_last


async def _mention_context(event: dict[str, Any], client) -> str:
    """Recent lines around an @mention, so a terse ping still has context.

    "advice?" on its own is unanswerable; the question it refers to is usually
    the message right before it in the channel or thread.
    """
    channel = event.get("channel") or ""
    if not channel:
        return ""
    if event.get("thread_ts"):
        lines, _ = await _thread_context(
            client,
            channel,
            event["thread_ts"],
            event.get("ts"),
            runtime.bot_user_id or "",
        )
    else:
        lines, _ = await _channel_context(
            client, channel, event.get("ts"), runtime.bot_user_id or ""
        )
    return "\n".join(lines[-4:])


async def _maybe_ambient(event: dict[str, Any], client) -> None:
    """Let jev decide whether an unaddressed channel message deserves a reply."""
    settings = runtime.settings
    if not ambient.enabled(runtime.db):
        return
    channel = event.get("channel")
    user_id = event.get("user")
    text = (event.get("text") or "").strip()

    if not channel or not user_id or not text:
        return
    if mutes.is_muted(runtime.db, channel, None):
        return
    from bot.features.help import is_help_channel

    if is_help_channel(runtime.db, channel):
        # The help flow owns top-level questions; it offers a first pass only
        # when the asker asks for one. Ambient replies would double up.
        return
    from bot.features.snippets import is_snippet_trigger

    if is_snippet_trigger(text):
        # `?name` is a canned reply, not an invitation for the model to chime in.
        return
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return
    if runtime.agent is None or runtime.gate is None or not settings.ai_enabled:
        return
    if not ambient.allowed(settings, runtime.db, channel):
        return
    # mentions are handled by app_mention, threads by _handle_thread_continuation
    if event.get("thread_ts"):
        return
    if f"<@{runtime.bot_user_id}>" in text:
        return
    if runtime.user_id and f"<@{runtime.user_id}>" in text:
        return
    if len(text) < 4:
        return
    if gate_retry_after(user_id):
        return
    if is_quiet_now(settings):
        return
    if runtime.db is not None and not proactive_available(runtime.db, settings):
        return

    cooldown = settings.ai_ambient_cooldown
    last = _last_ambient.get(channel, _NEVER)
    if cooldown and time.monotonic() - last < cooldown:
        return

    user_name = await _user_name(client, user_id)
    channel_name = await _channel_name(client, channel)
    recent, bot_last = await _channel_context(
        client, channel, event.get("ts"), runtime.bot_user_id or ""
    )
    decision = await runtime.gate.decide(
        text=text,
        channel_name=channel_name,
        user_name=user_name,
        user_id=user_id,
        recent=recent,
        bot_last=bot_last,
        require_addressed=True,
    )
    if not decision.reply:
        return

    _last_ambient[channel] = time.monotonic()
    logger.info("gate let %s through in %s (%s)", user_id, channel, decision.kind)
    posted = await _handle_channel(
        event,
        client,
        text=incoming_text(
            text,
            bot_user_id=runtime.bot_user_id,
            assistant_user_id=runtime.user_id or "",
        )
        or text,
        thread_ts=event.get("ts"),
        trigger="ambient",
        jev=decision.hint(),
        context="\n".join(recent[-4:]),
    )
    if posted and runtime.db is not None:
        # Deciding to stay quiet doesn't use up one of the day's unprompted replies.
        note_proactive(runtime.db, settings)


async def _user_name(client, user_id: str) -> str:
    cached = _names.get(user_id)
    if cached and time.monotonic() - cached[0] < _NAME_TTL:
        return cached[1]
    name = display_name(await user_info(client, user_id))
    _names[user_id] = (time.monotonic(), name)
    return name


async def _channel_name(client, channel_id: str) -> str:
    key = f"ch:{channel_id}"
    cached = _names.get(key)
    if cached and time.monotonic() - cached[0] < _NAME_TTL:
        return cached[1]
    info = await channel_info(client, channel_id) or {}
    name = f"#{info.get('name')}" if info.get("name") else "a channel"
    _names[key] = (time.monotonic(), name)
    return name


async def _handle_channel(
    event: dict[str, Any],
    client,
    *,
    text: str,
    thread_ts: str | None = None,
    trigger: str = "mention",
    jev: str = "",
    images: list[str] | None = None,
    context: str = "",
) -> bool:
    settings = runtime.settings
    channel = event.get("channel")
    user_id = event.get("user")
    if not channel or not user_id:
        return False
    if not settings.ai_enabled or runtime.agent is None:
        return False
    if runtime.db is not None and runtime.db.is_opted_out(user_id):
        return False
    text = text.strip()
    if not text and not images:
        text = "hey"
    elif not text and images:
        text = "Look at this image."
    if asks_for_silence(text) or is_ignored_message(text):
        await _note_silence(
            user_id=user_id,
            text=text,
            is_dm=False,
            channel=channel,
            thread_ts=thread_ts or event.get("thread_ts"),
            client=client,
        )
        return False
    retry = user_retry_after(user_id)
    if retry:
        if trigger in {"ambient", "thread_followup"}:
            return False  # nobody asked, so nobody needs to hear about a limit
        await post_ephemeral(
            client, channel, user_id, f"slow down a lil, try again in {retry}s :3"
        )
        return False
    root_ts = thread_ts or event.get("thread_ts") or event.get("ts")
    prefix = "mpim" if event.get("channel_type") == "mpim" else "ch"
    conversation = f"{prefix}:{channel}:{root_ts}"
    message_ts = event.get("ts")
    reply_thread_ts = (
        None
        if event.get("channel_type") == "mpim" and not event.get("thread_ts")
        else root_ts
    )

    if message_ts and trigger in {"mention", "mpim_mention", "named", "thread_followup"}:
        await react(client, channel, message_ts, "eyes")
    turn_meta: dict[str, Any] = {}
    surface = ReplySurface(
        client,
        channel,
        reply_thread_ts,
        enabled=stream_enabled(
            runtime.db,
            settings,
            user_id=user_id,
            trigger=trigger,
            secret=None,
            thread_ts=reply_thread_ts,
        ),
        recipient_team_id=runtime.team_id,
        recipient_user_id=user_id,
    )
    streamed = await surface.start()
    progress = surface if streamed else ProgressReporter(
        client,
        channel,
        reply_thread_ts,
        enabled=progress_enabled(settings, runtime.db, trigger),
    )
    if not streamed:
        progress.start()
    posted = False
    try:
        try:
            async with boi_typing(channel, reply_thread_ts), runtime.lock(conversation):
                answer = await run_turn(
                    conversation,
                    runtime.agent.reply(
                        conversation=conversation,
                        user_id=user_id,
                        text=text,
                        channel_id=channel,
                        thread_ts=reply_thread_ts,
                        is_dm=False,
                        is_mpim=event.get("channel_type") == "mpim",
                        trigger=trigger,
                        jev=jev,
                        images=images,
                        context=context,
                        public_veto=event.get("channel_type") == "channel",
                        safety_review=True,
                        message_ts=message_ts,
                        progress=progress,
                        meta=turn_meta,
                    ),
                    user_id=user_id,
                    channel_id=channel,
                    thread_ts=reply_thread_ts,
                )
        except asyncio.CancelledError:
            logger.info("channel turn cancelled in %s", conversation)
            try:
                await post(client, channel, "_stopped._", thread_ts=reply_thread_ts)
            except Exception:  # noqa: BLE001 - the notice is best effort
                pass
            return False
        if not answer or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}:
            await progress.finish()
            if not turn_meta.get("reaction"):
                return False
            # Reacting is answering: the thread is ours and cooldowns count it.
            runtime.db.mark_thread(channel, root_ts, owner="bot")
            return True
        sent: list[str] = []
        if streamed:
            delivered = await progress.finish(answer)
            sent = [surface.ts] if delivered and surface.ts else []
            if not delivered:
                sent = await _post_chunks(
                    client, channel, answer, thread_ts=reply_thread_ts
                )
        else:
            await progress.finish()
            sent = await _post_chunks(client, channel, answer, thread_ts=reply_thread_ts)
        if sent:
            record_answer(
                runtime.db,
                message_ts=sent[0],
                channel_id=channel,
                thread_ts=reply_thread_ts,
                meta=turn_meta,
            )
        runtime.db.mark_thread(channel, root_ts, owner="bot")
        posted = True
    except Exception:
        logger.exception("channel agent turn failed")
        if trigger not in {"ambient", "thread_followup"}:
            await post(client, channel, TURN_FAILED, thread_ts=reply_thread_ts)
            posted = True
    finally:
        await progress.finish()
        if (
            message_ts
            and trigger in {"mention", "mpim_mention", "named", "thread_followup"}
            and turn_meta.get("reaction") != "eyes"
        ):
            await unreact(client, channel, message_ts, "eyes")
    return posted
