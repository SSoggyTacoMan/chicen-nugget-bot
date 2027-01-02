"""AI-powered slash commands: /ask, /summarize, /forget and /imagine."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from bot import image_access
from bot.ai import images as image_settings
from bot.ai import tts
from bot.ai.gate import IMAGE_CHECK_DOWN, SAFETY_CHECK_DOWN, Gate, SafetyVerdict
from bot.ai.limits import user_retry_after
from bot.config import dm_ai_allowed
from bot.features import control as control_channel
from bot.runtime import runtime
from bot.slack_api import (
    _download_capped,
    _sniff_image_mime,
    error_code,
    is_private_host,
    post,
    post_ephemeral,
    public_http,
)
from bot.utils.text import (
    chat_chunks,
    chunk_options,
    disarm_broadcasts,
    escape_mrkdwn,
    format_mrkdwn,
    inline_code,
    redact_error,
)
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

MAX_SUMMARY_MESSAGES = 200
MAX_TRANSCRIPT_CHARS = 45_000

ASK_SYSTEM = """you are {bot}, everyone's slightly chaotic friend in a hack club slack, answering a one-off question.
lowercase, like a text. warm, dry, a joke if it fits what they said. silly question, silly answer. answer first, in as few sentences as it needs, under 250 words.
if they ask you to choose, choose and say why. no greeting, no offers, no recap.
use slack mrkdwn: *bold*, _italic_, `code`. no headings, no em dashes.
you have no tools here, so you can't look anything up. never invent links, versions, prices or quotes.
if the answer could have changed or you're not sure, say that in a few words. keep it fine for all ages.
current time: {now}."""

SUMMARY_SYSTEM = """you are {bot}, writing a short catch-up for a Slack channel.
3-6 short bullets, lowercase, like telling a friend what they missed: decisions, questions, links,
and anything someone should act on. skip small talk and bot noise. use Slack mrkdwn. no headings.
if nothing important happened, say that in one line. current time: {now}."""


# ---------------------------------------------------------------------- /ask
async def cmd_ask(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    question = (command.get("text") or "").strip()[:8000]
    if not await _ai_ready(client, channel, user):
        return
    if not _ai_allowed(channel, user):
        await post_ephemeral(
            client,
            channel,
            user,
            "i'm not allowed to use ai here. add this channel to `AI_CHANNELS`, "
            "or ask the owner for DM access.",
        )
        return
    if not question:
        await post_ephemeral(client, channel, user, "usage: `/nugget ask <question>`")
        return
    retry = user_retry_after(user)
    if retry:
        await post_ephemeral(client, channel, user, f"slow down a lil, try again in {retry}s :3")
        return

    await post_ephemeral(client, channel, user, ":brain: thinking…")
    answer = await runtime.agent.complete(
        system=ASK_SYSTEM.format(
            bot=runtime.settings.bot_name,
            now=datetime.now(tzinfo()).strftime("%A %d %B %Y, %H:%M %Z"),
        ),
        text=question,
        max_tokens=min(runtime.settings.ai_max_tokens, 900),
        user_id=user,
        detailed_errors=channel.startswith("D") and runtime.settings.is_admin(user),
    )
    await _post_answer(client, channel, user, question, answer)


async def _public_verdict(text: str, user: str) -> SafetyVerdict:
    """Screen generated text before it is posted in a shared channel."""
    gate = runtime.gate or Gate(runtime.settings, budget=getattr(runtime, "budget", None))
    return await gate.review(text, user_id=user)


async def _post_answer(client, channel: str, user: str, question: str, answer: str) -> None:
    verdict = (
        SafetyVerdict(allowed=True)
        if channel.startswith("D")
        else await _public_verdict(answer, user)
    )
    if not verdict.allowed:
        await post_ephemeral(
            client,
            channel,
            user,
            SAFETY_CHECK_DOWN
            if verdict.unavailable
            else "i can't post that answer here. try rephrasing?",
        )
        return
    max_fragments, delay = chunk_options(runtime.settings)
    chunks = chat_chunks(
        disarm_broadcasts(format_mrkdwn(answer)),
        max_fragments=max_fragments,
    )
    if not chunks:
        chunks = ["i blanked on that one. try rephrasing?"]
    header = f":speech_balloon: <@{user}> asked: {escape_mrkdwn(question)}"
    for index, chunk in enumerate(chunks):
        text = f"{header}\n\n{chunk}" if index == 0 else chunk
        await post(client, channel, text)
        if index + 1 < len(chunks) and delay > 0:
            await asyncio.sleep(delay)


# ---------------------------------------------------------------- /summarize
async def cmd_summarize(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    if not await _ai_ready(client, channel, user):
        return
    if channel.startswith("D"):
        await post_ephemeral(client, channel, user, "run `/nugget summarize` in a channel, not in DMs.")
        return
    if not _ai_allowed(channel, user):
        await post_ephemeral(
            client,
            channel,
            user,
            "i'm not allowed to use ai in this channel. add it to `AI_CHANNELS` first.",
        )
        return
    retry = user_retry_after(user)
    if retry:
        await post_ephemeral(client, channel, user, f"slow down a lil, try again in {retry}s :3")
        return

    limit = _summary_limit(command.get("text"))
    await post_ephemeral(client, channel, user, f":mag: reading the last {limit} messages…")
    try:
        transcript = await _fetch_transcript(client, channel, limit)
    except Exception as exc:  # noqa: BLE001
        await post_ephemeral(
            client,
            channel,
            user,
            f"couldn't read this channel: `{inline_code(error_code(exc))}`. am i invited here?",
        )
        return
    if len(transcript) < 3:
        await post_ephemeral(
            client, channel, user, "not enough recent messages to summarise. talk more :3"
        )
        return

    body = "\n".join(transcript)[:MAX_TRANSCRIPT_CHARS]
    summary = await runtime.agent.complete(
        system=SUMMARY_SYSTEM.format(
            bot=runtime.settings.bot_name,
            now=datetime.now(tzinfo()).strftime("%A %d %B %Y, %H:%M %Z"),
        ),
        text=f"channel: <#{channel}>\n\n{body}",
        max_tokens=min(runtime.settings.ai_max_tokens, 900),
        user_id=user,
    )
    header = f":newspaper: *catch-up for <#{channel}>* - last {len(transcript)} messages"
    verdict = await _public_verdict(summary, user)
    if not verdict.allowed:
        await post_ephemeral(
            client,
            channel,
            user,
            SAFETY_CHECK_DOWN
            if verdict.unavailable
            else "that catch-up isn't something i should post here.",
        )
        return
    max_fragments, delay = chunk_options(runtime.settings)
    chunks = chat_chunks(
        disarm_broadcasts(format_mrkdwn(summary)),
        max_fragments=max_fragments,
    )
    if not chunks:
        chunks = ["nothing memorable happened."]
    for index, chunk in enumerate(chunks):
        text = f"{header}\n\n{chunk}" if index == 0 else chunk
        await post(client, channel, text)
        if index + 1 < len(chunks) and delay > 0:
            await asyncio.sleep(delay)


def _summary_limit(text: str | None) -> int:
    match = re.search(r"\d+", text or "")
    if not match:
        return 50
    return max(10, min(MAX_SUMMARY_MESSAGES, int(match.group(0))))


async def _fetch_transcript(client, channel: str, limit: int) -> list[str]:
    response = await client.conversations_history(channel=channel, limit=limit)
    messages = list(response.get("messages") or [])
    messages.reverse()
    tz = tzinfo()
    lines: list[str] = []
    for message in messages:
        if message.get("subtype") in {"channel_join", "channel_leave", "channel_topic", "channel_purpose"}:
            continue
        text = (message.get("text") or "").strip().replace("\n", " ")
        if not text:
            continue
        speaker = message.get("user") or message.get("bot_id") or "unknown"
        stamp = message.get("ts") or ""
        try:
            when = datetime.fromtimestamp(float(stamp), tz).strftime("%a %H:%M")
        except (TypeError, ValueError, OSError):
            when = "??:??"
        lines.append(f"[{when}] <@{speaker}>: {text[:700]}")
    return lines


# ------------------------------------------------------------------- /forget
def _forget_query(raw: str) -> tuple[str, bool]:
    """Split 'everything about X' into (query, all_conversations)."""
    match = re.match(
        r"^(?:(everything|all)\s+about|about)(?:\s+(.*))?$",
        raw,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        return (match.group(2) or "").strip(), bool(match.group(1))
    return raw.strip(), False


def _forget_count(raw: str) -> int | None:
    if not raw.isascii() or not raw.isdecimal():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _looks_like_count(raw: str) -> bool:
    """Catch signed/Unicode numeric input so it is not treated as a search."""
    return bool(raw) and all(ch.isdigit() or ch in "+-" for ch in raw)


def _forget_private(user: str) -> bool:
    """Whether this caller may delete owner-private notes and cross-chat turns."""
    settings = runtime.settings
    policy = getattr(settings, "private_access", None)
    if callable(policy):
        try:
            return bool(policy(user))
        except Exception:  # noqa: BLE001 - a broken policy must fail closed
            return False
    return user == getattr(settings, "owner_user_id", None) or bool(
        getattr(settings, "is_admin", lambda _user: False)(user)
        and getattr(settings, "admin_private_access", False)
    )


def _channel_thread_keys(channel: str, thread_ts: str) -> list[str]:
    """Bot-app and Boi use different channel/MPIM conversation keys."""
    keys = [f"control:{channel}"] if control_channel.is_control_channel(channel) else []
    if not thread_ts:
        return keys
    keys.extend(
        [
            f"ch:{channel}:{thread_ts}",
            f"mpim:{channel}:{thread_ts}",
            f"mpim:{channel}",
            f"user_ch:{channel}:{thread_ts}",
            f"user_mpim:{channel}",
            f"user_mpim:{channel}:{thread_ts}",
        ]
    )
    return keys


def _dm_forget_keys(conversation: str, user: str) -> list[str]:
    """Clear the managed bot chat and Boi's single DM conversation."""
    keys = [conversation]
    boi = f"user_dm:{user}"
    if boi not in keys:
        keys.append(boi)
    return keys


async def cmd_forget(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    settings = runtime.settings
    raw = (command.get("text") or "").strip()
    target = raw.lower()

    if channel.startswith("D"):
        from bot.features import dm_chats

        db = runtime.db
        if target == "everything":
            await post_ephemeral(
                client,
                channel,
                user,
                "did you mean `/nugget forget everything about <topic>`? "
                "use `/nugget forget all` to wipe every DM chat.",
            )
            return
        if target in {"all", "*"}:
            cleared = db.clear_history(f"dm:{user}")
            cleared += db.clear_history(f"user_dm:{user}")
            cleared += db.clear_history_prefix(f"dm:{user}:")
            cleared += db.clear_history_prefix(f"user_dm:{user}:")
            cleared += dm_chats.clear_all_secret(user)
            for row in db.secret_threads(user, limit=100):
                db.unmark_secret_thread(user, str(row["thread_ts"]))
            db.set_active_dm_chat(user, None)
            await post_ephemeral(
                client,
                channel,
                user,
                f"wiped *{cleared}* stored turns from every DM chat. notes are untouched. :broom:",
            )
            return

        active = db.active_dm_chat(user)
        thread_ts = str(command.get("thread_ts") or "").strip()
        chats_enabled = bool(getattr(settings, "dm_chats", True))
        secret_thread = ""
        if thread_ts and db.is_secret_thread(user, thread_ts):
            secret_thread = thread_ts
        elif active and db.is_secret_thread(user, active):
            secret_thread = str(active)
        if secret_thread:
            chat = dm_chats.secret_chat(user, secret_thread)
            if raw:
                count = _forget_count(raw)
                if count is None and _looks_like_count(raw):
                    await post_ephemeral(
                        client, channel, user, "give me a number between 1 and 200."
                    )
                    return
                if count is not None:
                    if count < 1 or count > 200:
                        await post_ephemeral(
                            client, channel, user, "give me a number between 1 and 200."
                        )
                        return
                    removed = chat.forget_recent(count) if chat else 0
                    await post_ephemeral(
                        client,
                        channel,
                        user,
                        f"wiped *{removed}* recent in-memory turns from this secret chat.",
                    )
                    return
                query, _ = _forget_query(raw)
                if not query:
                    await post_ephemeral(
                        client, channel, user, "tell me what to forget, e.g. `/nugget forget about coffee`."
                    )
                    return
                removed = chat.forget_matching(query) if chat else 0
                await post_ephemeral(
                    client,
                    channel,
                    user,
                    f"wiped *{removed}* in-memory turns from this secret chat.",
                )
                return
            cleared = dm_chats.clear_secret(user, secret_thread)
            await post_ephemeral(
                client,
                channel,
                user,
                f"wiped *{cleared}* in-memory turns from this secret chat. "
                "it is still active; `/nugget end` also closes it.",
            )
            return

        if chats_enabled and thread_ts:
            conversation = f"dm:{user}:{thread_ts}"
            label = "this thread"
        elif chats_enabled and active:
            conversation = f"dm:{user}:{active}"
            label = "this chat"
        else:
            conversation = f"dm:{user}"
            label = "our DM"
        private = _forget_private(user)
        count = _forget_count(raw)
        if count is None and _looks_like_count(raw):
            await post_ephemeral(
                client, channel, user, "give me a number between 1 and 200."
            )
            return
        if count is not None:
            if count < 1 or count > 200:
                await post_ephemeral(
                    client, channel, user, "give me a number between 1 and 200."
                )
                return
            cleared = sum(
                db.delete_recent_messages(key, count)
                for key in _dm_forget_keys(conversation, user)
            )
            await post_ephemeral(
                client,
                channel,
                user,
                f"wiped *{cleared}* most recent stored turns from {label}. "
                "notes are untouched. :broom:",
            )
            return
        if raw:
            query, all_scope = _forget_query(raw)
            if not query:
                await post_ephemeral(
                    client, channel, user, "tell me what to forget, e.g. `/nugget forget about coffee`."
                )
                return
            if all_scope and not private:
                # Cross-chat search includes other people's DMs and notes.
                all_scope = False
            from bot.ai.tools import prune_note_bullets

            notes = db.delete_notes_matching(query) if private else 0
            if all_scope:
                turns = db.delete_messages_matching(query, None)
            else:
                turns = sum(
                    db.delete_messages_matching(query, key)
                    for key in _dm_forget_keys(conversation, user)
                )
            md_pruned = prune_note_bullets(settings, query) if private else 0
            where = "every saved chat" if all_scope else label
            parts: list[str] = []
            if turns:
                parts.append(f"*{turns}* stored turns from {where}")
            if notes:
                parts.append(f"*{notes}* notes")
            if md_pruned:
                parts.append(f"*{md_pruned}* note lines")
            if parts:
                await post_ephemeral(
                    client,
                    channel,
                    user,
                    f"wiped {' and '.join(parts)}. "
                    "slack still keeps its own copy. :broom:",
                )
            else:
                await post_ephemeral(
                    client,
                    channel,
                    user,
                    f"nothing to forget was found in {where}.",
                )
            return
        cleared = db.clear_history(conversation)
        await post_ephemeral(
            client,
            channel,
            user,
            f"wiped *{cleared}* stored turns from {label}. notes are untouched. :broom:",
        )
        return

    if not (user == getattr(settings, "owner_user_id", "") or settings.is_admin(user)):
        await post_ephemeral(client, channel, user, "only admins can wipe channel memory.")
        return
    if target == "everything":
        await post_ephemeral(
            client,
            channel,
            user,
            "did you mean `/nugget forget everything about <topic>`? "
            "use `/nugget forget` to wipe every ai thread in this channel.",
        )
        return
    if target in {"all", "*"}:
        raw = ""
    private = _forget_private(user)
    thread_ts = str(command.get("thread_ts") or "").strip()
    conversations = _channel_thread_keys(channel, thread_ts)
    count = _forget_count(raw)
    if count is None and _looks_like_count(raw):
        await post_ephemeral(
            client, channel, user, "give me a number between 1 and 200."
        )
        return
    if count is not None:
        if not conversations:
            await post_ephemeral(
                client,
                channel,
                user,
                "Slack can't run slash commands inside threads. mention me in "
                "the thread and ask me to forget that, or use `/nugget forget` "
                "to wipe every ai thread in this channel.",
            )
            return
        if count < 1 or count > 200:
            await post_ephemeral(
                client, channel, user, "give me a number between 1 and 200."
            )
            return
        cleared = sum(
            runtime.db.delete_recent_messages(key, count) for key in conversations
        )
        await post_ephemeral(
            client,
            channel,
            user,
            f"wiped *{cleared}* most recent stored turns from this thread. :broom:",
        )
        return
    if raw:
        query, all_scope = _forget_query(raw)
        if not query:
            await post_ephemeral(
                client,
                channel,
                user,
                "tell me what to forget, e.g. `/nugget forget about coffee`.",
            )
            return
        if all_scope and not private:
            all_scope = False
        if not all_scope and not conversations:
            await post_ephemeral(
                client,
                channel,
                user,
                "Slack can't run slash commands inside threads. mention me in "
                "the thread and ask me to forget that, or use `/nugget forget` "
                "to wipe every ai thread in this channel.",
            )
            return
        from bot.ai.tools import prune_note_bullets

        notes = runtime.db.delete_notes_matching(query) if private else 0
        if all_scope:
            turns = runtime.db.delete_messages_matching(query, None)
            where = "every saved chat"
        else:
            turns = sum(
                runtime.db.delete_messages_matching(query, key)
                for key in conversations
            )
            where = "this thread"
        md_pruned = prune_note_bullets(settings, query) if private else 0
        parts: list[str] = []
        if turns:
            parts.append(f"*{turns}* stored turns from {where}")
        if notes:
            parts.append(f"*{notes}* notes")
        if md_pruned:
            parts.append(f"*{md_pruned}* note lines")
        if parts:
            await post_ephemeral(
                client,
                channel,
                user,
                f"wiped {' and '.join(parts)}. :broom:",
            )
        else:
            await post_ephemeral(
                client,
                channel,
                user,
                f"nothing to forget was found in {where}.",
            )
        return
    cleared = runtime.db.clear_history_prefix(f"ch:{channel}:")
    cleared += runtime.db.clear_history_prefix(f"user_ch:{channel}:")
    cleared += runtime.db.clear_history(f"mpim:{channel}")
    cleared += runtime.db.clear_history_prefix(f"mpim:{channel}:")
    cleared += runtime.db.clear_history(f"user_mpim:{channel}")
    cleared += runtime.db.clear_history_prefix(f"user_mpim:{channel}:")
    cleared += runtime.db.clear_history(f"control:{channel}")
    await post_ephemeral(
        client,
        channel,
        user,
        f"wiped *{cleared}* stored turns from every ai thread in this channel. :broom:",
    )


# ------------------------------------------------------------------ /imagine
# inline-base64 image completions can be several MB; cap the buffered body
MAX_IMAGE_RESPONSE_BYTES = 12_000_000
# Editing takes existing images as input; match Gorkie's edit limits.
MAX_IMAGE_REFERENCES = 4
MAX_REFERENCE_IMAGE_BYTES = 8 * 1024 * 1024
_REFERENCE_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)


class ImageError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class ReferenceImageError(ImageError):
    """A user-facing invalid or oversized reference image."""


async def cmd_imagine(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    settings = runtime.settings
    cfg = image_settings.imagine_config(settings, runtime.db)
    if not image_access.can_generate(settings, runtime.db, user):
        await post_ephemeral(
            client,
            channel,
            user,
            "image generation is limited. ask an admin to add you to the image allowlist.",
        )
        return
    if not settings.ai_api_key or not cfg.model:
        await post_ephemeral(
            client,
            channel,
            user,
            "image generation is off. set `AI_API_KEY` and `IMAGINE_MODEL` first.",
        )
        return
    if await _budget_blocked(client, channel, user):
        return
    prompt, ratio = _parse_imagine(command.get("text") or "")
    if not prompt:
        await post_ephemeral(
            client,
            channel,
            user,
            "usage: `/nugget imagine a tiny nugget astronaut --wide` (ratios: `--square`, `--wide`, `--tall`, `--ratio 4:3`)",
        )
        return
    gate = runtime.gate or Gate(settings, budget=getattr(runtime, "budget", None))
    verdict = await gate.review(prompt, user_id=user)
    if not verdict.allowed:
        await post_ephemeral(
            client,
            channel,
            user,
            IMAGE_CHECK_DOWN
            if verdict.unavailable
            else "i can't make that one. image prompts have to stay sfw and respectful.",
        )
        return
    retry = user_retry_after(user)
    if retry:
        await post_ephemeral(client, channel, user, f"slow down a lil, try again in {retry}s :3")
        return

    await post_ephemeral(client, channel, user, ":art: painting… this takes a few seconds.")
    try:
        image, mime = await _generate_image(prompt, ratio)
    except ImageError as exc:
        await post_ephemeral(client, channel, user, _image_error(exc))
        return
    except Exception:
        logger.exception("image generation failed")
        await post_ephemeral(client, channel, user, "that image didn't work out, something broke on my end. try again in a bit.")
        return

    if runtime.budget is not None:
        runtime.budget.record(
            kind="image",
            model=cfg.model or "image",
            user_id=user,
            cost_usd=cfg.cost_usd,
        )

    extension = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif"}.get(
        mime, "png"
    )
    try:
        await client.files_upload_v2(
            channel=channel,
            file=image,
            filename=f"nugget-{int(time.time())}.{extension}",
            initial_comment=(
                f":art: <@{user}> imagined: "
                f"{disarm_broadcasts(escape_mrkdwn(prompt))}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        if code == "missing_scope":
            hint = "i need the `files:write` bot scope: reinstall the app from the manifest."
        elif code == "not_in_channel":
            hint = "invite me to this channel first."
        else:
            hint = "check my logs for the slack error."
        await post_ephemeral(client, channel, user, f"couldn't upload the image (`{inline_code(str(code))}`). {hint}")


# ------------------------------------------------------------------- /speak
async def cmd_speak(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    text = (command.get("text") or "").strip()
    settings = runtime.settings
    cfg = tts.voice_config(settings, runtime.db)
    if user != settings.owner_user_id and not settings.is_admin(user):
        await post_ephemeral(
            client, channel, user, "voice clips are admin-only right now."
        )
        return
    if not settings.ai_api_key or not cfg.model:
        await post_ephemeral(
            client,
            channel,
            user,
            "voice is off. set `TTS_MODEL` and `AI_API_KEY`, then restart me.",
        )
        return
    if not await _ai_ready(client, channel, user):
        return
    if not _ai_allowed(channel, user):
        await post_ephemeral(
            client,
            channel,
            user,
            "i'm not allowed to use ai in this channel. add it to `AI_CHANNELS` first.",
        )
        return
    if not text:
        await post_ephemeral(
            client,
            channel,
            user,
            f"usage: `/nugget speak <text>` (up to {cfg.max_chars} characters)",
        )
        return
    retry = user_retry_after(user)
    if retry:
        await post_ephemeral(client, channel, user, f"slow down a lil, try again in {retry}s :3")
        return

    clipped = tts.clip_text(text, cfg.max_chars)
    if not channel.startswith("D"):
        verdict = await _public_verdict(clipped, user)
        if not verdict.allowed:
            await post_ephemeral(
                client,
                channel,
                user,
                SAFETY_CHECK_DOWN
                if verdict.unavailable
                else "i can't say that here. try different words.",
            )
            return
    await post_ephemeral(client, channel, user, ":microphone: recording…")
    try:
        audio, _, extension = await tts.synthesize(clipped, settings, db=runtime.db)
    except tts.TTSError as exc:
        await post_ephemeral(client, channel, user, _tts_error(exc))
        return
    except Exception:
        logger.exception("tts failed")
        await post_ephemeral(client, channel, user, "that clip didn't work out, something broke on my end. try again in a bit.")
        return

    if runtime.budget is not None:
        runtime.budget.record(
            kind="tts",
            model=cfg.model,
            user_id=user,
            cost_usd=len(clipped) / 1000 * cfg.cost_per_1k_chars,
        )

    try:
        await client.files_upload_v2(
            channel=channel,
            file=audio,
            filename=f"nugget-{int(time.time())}.{extension}",
            title="voice clip",
            initial_comment=f":microphone: <@{user}>",
        )
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        if code == "missing_scope":
            hint = "i need the `files:write` bot scope: reinstall the app from the manifest."
        elif code == "not_in_channel":
            hint = "invite me to this channel first."
        else:
            hint = "check my logs for the slack error."
        await post_ephemeral(client, channel, user, f"couldn't upload the voice clip (`{inline_code(str(code))}`). {hint}")


def _tts_error(exc: tts.TTSError) -> str:
    if exc.status == 401:
        return "my ai key got rejected. check `AI_API_KEY`."
    if exc.status == 402:
        return "my hack club ai daily budget is used up. it resets at 00:00 UTC."
    if exc.status == 429:
        return "the voice model is rate limited right now. give it a minute."
    if exc.status in {0, 500, 502, 503, 504}:
        return "the voice model is having a moment. try again in a bit."
    if exc.status == 400:
        return "the voice model rejected that text. try shorter, simpler text."
    return f"voice generation failed (`{exc.status}`). try again?"


def _parse_imagine(text: str) -> tuple[str, str]:
    ratio = "1:1"
    prompt = (text or "").strip()
    flags = {
        "--square": "1:1",
        "--wide": "16:9",
        "--landscape": "16:9",
        "--tall": "9:16",
        "--portrait": "9:16",
    }
    for flag, value in flags.items():
        if flag in prompt:
            prompt = re.sub(rf"\s*{re.escape(flag)}\b", "", prompt)
            ratio = value
    match = re.search(r"--ratio\s+(\d{1,2}:\d{1,2})", prompt)
    if match:
        candidate = match.group(1)
        if candidate in {"1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"}:
            ratio = candidate
        prompt = prompt[: match.start()] + prompt[match.end() :]
    return prompt.strip()[:4000], ratio


MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000


def _decode_data_image(url: str) -> tuple[bytes, str]:
    """Decode a data:image/...;base64 URL with a strict size bound."""
    header, separator, data = url.partition(",")
    if not separator or ";base64" not in header.lower():
        raise ImageError(502, "the model returned an unsupported image payload")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError) as exc:
        raise ImageError(502, "the model returned a malformed image") from exc
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ImageError(502, "the model returned an image that is too large")
    mime = header[5:].split(";")[0].strip().lower() or "image/png"
    return raw, mime


async def _download_generated_image(url: str) -> tuple[bytes, str]:
    """Fetch an image URL returned by a provider, with SSRF and size guards."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ImageError(502, "the model returned an unsupported image URL")
    if await is_private_host(parsed.hostname):
        raise ImageError(502, "the model returned an image URL pointing at a private host")
    try:
        async with public_http(
            timeout=30,
            follow_redirects=True,
        ) as http:
            status, raw, headers = await _download_capped(
                http, url, MAX_IMAGE_BYTES
            )
    except Exception as exc:  # noqa: BLE001
        raise ImageError(502, f"could not download the generated image: {redact_error(str(exc), 160)}") from exc
    if status != 200 or not raw:
        raise ImageError(502, f"the generated image download returned HTTP {status}")
    ctype = (headers.get("content-type") or "").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        raise ImageError(502, "the generated image URL did not return an image")
    return raw, ctype


def _validate_generated_image(raw: bytes, mime: str) -> tuple[bytes, str]:
    """Reject non-images and normalize uncommon formats to PNG for Slack."""
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ImageError(502, "the model returned an image that is too large")
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(raw)) as check:
            width, height = check.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise ImageError(502, "the model returned an image with unreasonable dimensions")
            check.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            fmt = (image.format or "").upper()
            if fmt in {"PNG", "JPEG", "GIF"}:
                return raw, {
                    "PNG": "image/png",
                    "JPEG": "image/jpeg",
                    "GIF": "image/gif",
                }[fmt]
            converted = io.BytesIO()
            image.convert("RGBA").save(converted, format="PNG")
            return converted.getvalue(), "image/png"
    except ImageError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImageError(502, "the model returned something that is not a usable image") from exc


def _prepare_reference_image(
    raw: bytes, label: str = "that reference image"
) -> tuple[bytes, str]:
    """Validate an input image for editing and return (bytes, sniffed mime)."""
    if not raw:
        raise ReferenceImageError(400, f"{label} is empty")
    if len(raw) > MAX_REFERENCE_IMAGE_BYTES:
        limit_mb = MAX_REFERENCE_IMAGE_BYTES // (1024 * 1024)
        raise ReferenceImageError(
            400, f"{label} is too large to edit (max {limit_mb}MB)"
        )
    mime = _sniff_image_mime(raw)
    if mime not in _REFERENCE_IMAGE_MIMES:
        raise ReferenceImageError(
            400, f"{label} isn't a png, jpeg, gif or webp image"
        )
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise ReferenceImageError(400, f"{label} has unreasonable dimensions")
            image.load()
    except ReferenceImageError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ReferenceImageError(400, f"{label} isn't a readable image") from exc
    return raw, mime


def _image_request_content(
    prompt: str, reference_images: list[tuple[bytes, str]] | None = None
) -> Any:
    """Build the model user content, attaching reference images when editing."""
    if not reference_images:
        return prompt
    parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for raw, mime in reference_images:
        encoded = base64.b64encode(raw).decode("ascii")
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            }
        )
    return parts


async def _generate_image(
    prompt: str,
    ratio: str,
    reference_images: list[tuple[bytes, str]] | None = None,
) -> tuple[bytes, str]:
    raw_refs = list(reference_images or [])
    if len(raw_refs) > MAX_IMAGE_REFERENCES:
        raise ReferenceImageError(
            400, f"up to {MAX_IMAGE_REFERENCES} reference images are supported"
        )
    prepared_refs: list[tuple[bytes, str]] = []
    for index, (raw, _mime) in enumerate(raw_refs, start=1):
        prepared_refs.append(
            await asyncio.to_thread(
                _prepare_reference_image, raw, f"reference image {index}"
            )
        )
    content = await asyncio.to_thread(_image_request_content, prompt, prepared_refs)
    settings = runtime.settings
    cfg = image_settings.imagine_config(settings, runtime.db)
    models = [model for model in (cfg.model, cfg.fallback) if model]
    models = list(dict.fromkeys(models))

    last: ImageError | None = None
    for model in models:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "modalities": ["image", "text"],
            "image_config": {"aspect_ratio": ratio},
            "stream": False,
        }
        try:
            # stream so an inline-base64 image response is still capped
            async with httpx.AsyncClient(timeout=120) as http, http.stream(
                "POST",
                f"{settings.ai_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.ai_api_key}"},
                json=payload,
            ) as response:
                    status = response.status_code
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_IMAGE_RESPONSE_BYTES:
                            break
            text = bytes(buf).decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            last = ImageError(0, f"request failed: {redact_error(str(exc), 160)}")
            logger.warning("image model %s failed: %s", model, redact_error(str(exc), 160))
            continue
        if status != 200:
            last = ImageError(status, text[:400])
            logger.warning(
                "image model %s returned %s: %s", model, status, redact_error(text, 200)
            )
            continue
        message = (((json.loads(text).get("choices") or [{}])[0]).get("message") or {}) if text else {}
        images = message.get("images") or []
        if not images:
            last = ImageError(502, "the model returned no image")
            continue
        first = images[0] if isinstance(images[0], dict) else {}
        image_url = first.get("image_url")
        url = (
            str(image_url.get("url") or "")
            if isinstance(image_url, dict)
            else str(image_url or "")
        )
        try:
            if url.startswith("data:"):
                raw, mime = _decode_data_image(url)
            elif url.startswith(("http://", "https://")):
                raw, mime = await _download_generated_image(url)
            elif first.get("b64_json"):
                raw = base64.b64decode(str(first["b64_json"]), validate=True)
                mime = "image/png"
                if not raw or len(raw) > MAX_IMAGE_BYTES:
                    raise ImageError(502, "the model returned an image that is too large")
            else:
                raise ImageError(502, "the model returned an image in an unsupported form")
            return _validate_generated_image(raw, mime)
        except (ValueError, TypeError) as exc:
            last = ImageError(502, f"could not decode the image: {redact_error(str(exc), 160)}")
        except ImageError as exc:
            last = exc
    if last:
        raise last
    raise ImageError(502, "no image model configured")


def _image_error(exc: ImageError) -> str:
    if exc.status == 402:
        return "my hack club ai daily budget is used up. it resets at 00:00 UTC."
    if exc.status == 429:
        return "the image model is rate limited right now. give it a minute."
    if exc.status in {502, 503, 504, 0}:
        return "the image model is having a moment. try again in a bit."
    if exc.status == 401:
        return "my ai key got rejected. check `AI_API_KEY`."
    return f"image generation failed (`{exc.status}`). try a different prompt?"


# ------------------------------------------------------------------- helpers
async def _ai_ready(client, channel: str, user: str) -> bool:
    if not runtime.settings.ai_enabled or runtime.agent is None:
        await post_ephemeral(
            client,
            channel,
            user,
            "my ai brain isn't configured. set `AI_API_KEY`, `AI_BASE_URL` and `AI_MODEL`, then restart me.",
        )
        return False
    if await _budget_blocked(client, channel, user):
        return False
    return True


async def _budget_blocked(client, channel: str, user: str) -> bool:
    budget = runtime.budget
    if budget is None:
        return False
    status = budget.status()
    if status.exhausted:
        await post_ephemeral(
            client,
            channel,
            user,
            f"i've used up my ai budget for today (${status.spent:.2f} of ${status.limit:.2f}). "
            "it resets at 00:00 UTC.",
        )
        return True
    user_status = budget.user_status(user)
    if user_status.exhausted:
        await post_ephemeral(
            client,
            channel,
            user,
            f"you've hit today's ai limit (${user_status.spent:.2f} of ${user_status.limit:.2f}). "
            "it resets at 00:00 UTC.",
        )
        return True
    return False


def _ai_allowed(channel: str, user_id: str = "") -> bool:
    settings = runtime.settings
    if channel.startswith("D"):
        return dm_ai_allowed(settings, user_id)
    return settings.ai_allowed(channel)


__all__ = ["_parse_imagine", "_summary_limit"]
