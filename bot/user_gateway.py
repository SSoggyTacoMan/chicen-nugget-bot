"""Real-time gateway client for the personal assistant user account.

Maintains a client WebSocket connection to Slack for:
1. Real-time typing indicators in DMs and threads ("User is typing...").
2. Direct message handling and explicit mentions for the personal AI assistant identity.

The "own slack account, always online, typing indicator" pattern is inspired by
noodle (https://github.com/MatthiasLubbertsen/noodle).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from collections import deque
from contextlib import asynccontextmanager, suppress
from typing import Any

import aiohttp
from slack_sdk.web.async_client import AsyncWebClient

from bot.ai.limits import user_retry_after
from bot.ai.turns import TURN_FAILED, TURN_FAILED_OPERATOR, registry, run_turn
from bot.boi_delivery import post_as_boi
from bot.features import control as control_channel
from bot.features import mutes
from bot.features import ping_police
from bot.features.bans import is_banned
from bot.features.followup import BOI_RE, conversation_lines, looks_like_followup
from bot.identity import assistant_name
from bot.runtime import runtime
from bot.slack_api import fetch_slack_images, message_text, transcribe_slack_audio
from bot.utils.text import (
    asks_for_silence,
    asks_to_be_left_alone,
    asks_to_come_back,
    chat_chunks,
    chunk_options,
    disarm_broadcasts,
    format_mrkdwn,
    has_owner_signature,
    incoming_text,
    is_ignored_message,
    stop_request_kind,
)

logger = logging.getLogger(__name__)

# (channel, thread_ts) -> monotonic time of boi's last unprompted thread reply.
_last_thread: dict[tuple[str, str], float] = {}
_THREAD_TRACKING_MAX = 500
# Reaction boi adds while it works on a message; doubles as the cross-process claim.
CLAIM_EMOJI = "eyes"


def _safe_ws_url(url: str) -> str:
    """Only let Slack gateway URLs receive the xoxc/xoxd credentials."""
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"wss", "ws"} or not host or parsed.username or parsed.password:
        return ""
    if host != "slack.com" and not host.endswith(".slack.com"):
        return ""
    return url


def _redact_gateway_error(value: object) -> str:
    """Exception strings can include the websocket URL and its token query."""
    return re.sub(r"(token=)[^&\s]+", r"\1***", str(value))


def _slack_error(exc: Exception) -> str:
    """The Slack API error code inside a SlackApiError, or ""."""
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        return str(response.get("error") or "")
    except Exception:  # noqa: BLE001
        return ""
# A missing entry must not look like "just replied" on a freshly booted host,
# where time.monotonic() is small.
_NEVER = float("-inf")


def _prune_tracking() -> None:
    """Drop stale cooldowns so a long-running process doesn't grow forever."""
    if len(_last_thread) <= _THREAD_TRACKING_MAX:
        return
    cutoff = time.monotonic() - 3600.0
    for key, stamp in list(_last_thread.items()):
        if stamp < cutoff:
            _last_thread.pop(key, None)


def _looks_named(text: str) -> bool:
    """True when a message addresses boi by name instead of @mentioning it."""
    return bool(BOI_RE.search(text or ""))


class UserGateway:
    def __init__(
        self,
        token: str,
        cookie: str | None = None,
        user_id: str = "",
        user_client: AsyncWebClient | None = None,
    ) -> None:
        self.token = token
        self.cookie = cookie
        self.user_id = user_id
        self.user_client = user_client
        self._running = False
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._session: aiohttp.ClientSession | None = None
        self._msg_id = 1
        self._task: asyncio.Task | None = None
        self._seen_ts: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._reconnect_url: str | None = None
        self._event_tasks: set[asyncio.Task] = set()

    async def _claim(self, channel: str, ts: str | None) -> bool:
        """Claim a message across processes before spending an AI turn on it.

        ``_seen_ts`` only dedupes inside this process. A second copy of the bot
        running with the same boi token (an old deploy, a laptop) would answer
        every message again and spend the quota twice. Slack lets one user add
        a given reaction to a message once, so the copy that loses the race
        gets ``already_reacted`` and stays quiet. Any other failure (missing
        scope, network) claims anyway: a duplicate beats a silent bot.
        """
        if not self.user_client or not channel or not ts:
            return True
        try:
            await self.user_client.reactions_add(
                channel=channel, timestamp=ts, name=CLAIM_EMOJI
            )
        except Exception as exc:  # noqa: BLE001 - only one error means "taken"
            if _slack_error(exc) == "already_reacted":
                logger.info(
                    "message %s in %s already claimed by another boi process; skipping",
                    ts,
                    channel,
                )
                return False
            logger.debug("claim reaction failed (%s); replying anyway", exc)
        return True

    async def _release(self, channel: str, ts: str | None) -> None:
        if not self.user_client or not channel or not ts:
            return
        with suppress(Exception):
            await self.user_client.reactions_remove(
                channel=channel, timestamp=ts, name=CLAIM_EMOJI
            )

    def _next_id(self) -> int:
        mid = self._msg_id
        self._msg_id += 1
        return mid

    async def send_typing(self, channel: str, thread_ts: str | None = None) -> None:
        """Send a typing indicator frame over the active websocket."""
        if not self._ws or self._ws.closed:
            return
        payload: dict[str, Any] = {
            "id": self._next_id(),
            "type": "typing",
            "channel": channel,
        }
        if thread_ts:
            payload["thread_ts"] = thread_ts
        try:
            await self._ws.send_json(payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug("failed to send typing indicator: %s", exc)

    async def _presence_loop(self) -> None:
        """Keep the user account presence active while connected."""
        while self._running and self._ws and not self._ws.closed:
            if self.user_client:
                with suppress(Exception):
                    await self.user_client.users_setPresence(presence="auto")
            with suppress(Exception):
                await self._ws.send_json({"id": self._next_id(), "type": "ping"})
            await asyncio.sleep(45.0)

    @asynccontextmanager
    async def typing(self, channel: str, thread_ts: str | None = None):
        """Context manager keeping the typing indicator active every ~2.5s."""
        stop_event = asyncio.Event()

        async def _typing_loop() -> None:
            while not stop_event.is_set():
                await self.send_typing(channel, thread_ts)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.5)
                except TimeoutError:
                    pass

        loop_task = asyncio.create_task(_typing_loop())
        try:
            yield
        finally:
            stop_event.set()
            loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await loop_task

    async def start(self) -> None:
        """Run the gateway connection loop."""
        self._running = True
        backoff = 1.0
        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        }
        if self.cookie:
            headers["Cookie"] = f"d={self.cookie}"

        while self._running:
            try:
                ws_url = _safe_ws_url(self._reconnect_url or "")
                self._reconnect_url = None

                async with aiohttp.ClientSession(headers=headers) as session:
                    self._session = session
                    if not ws_url:
                        async with session.post(
                            "https://slack.com/api/client.getWebSocketURL",
                            data={"token": self.token},
                        ) as resp:
                            data = await resp.json()

                        if not data.get("ok"):
                            logger.warning("failed to fetch gateway websocket URL: %s", data.get("error"))
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2, 30.0)
                            continue

                        primary_ws = _safe_ws_url(
                            str(data.get("primary_websocket_url") or "")
                        )
                        if not primary_ws:
                            logger.warning("slack returned an unsafe gateway websocket URL")
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2, 30.0)
                            continue
                        routing_context = data.get("routing_context")
                        params = {
                            "token": self.token,
                            "sync_desync": "1",
                            "slack_client": "desktop",
                            "start_args": "?agent=client&org_wide_aware=true&connect_only=true",
                            "no_query_on_subscribe": "1",
                            "flannel": "3",
                            "lazy_channels": "1",
                            "gateway_server": routing_context or "",
                            "batch_presence_aware": "1",
                        }
                        ws_url = f"{primary_ws}?{urllib.parse.urlencode(params)}"

                    logger.info("connecting to user gateway websocket...")

                    async with session.ws_connect(ws_url, heartbeat=20.0) as ws:
                        self._ws = ws
                        backoff = 1.0
                        logger.info("user gateway connected as %s", self.user_id)

                        # Set presence active
                        if self.user_client:
                            with suppress(Exception):
                                await self.user_client.users_setPresence(presence="auto")

                        presence_task = asyncio.create_task(self._presence_loop())
                        try:
                            async for msg in ws:
                                if not self._running:
                                    break
                                if msg.type == aiohttp.WSMsgType.TEXT:
                                    try:
                                        event = msg.json()
                                        event_task = asyncio.create_task(self._handle_event(event))
                                        self._event_tasks.add(event_task)
                                        event_task.add_done_callback(self._event_tasks.discard)
                                    except Exception as exc:  # noqa: BLE001
                                        logger.debug("error handling gateway frame: %s", exc)
                                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                        finally:
                            presence_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await presence_task
            except asyncio.CancelledError:
                self._running = False
                self._ws = None
                self._session = None
                raise
            except Exception as exc:  # noqa: BLE001
                if self._running:
                    logger.warning(
                        "user gateway connection error: %s (reconnecting in %.1fs)",
                        _redact_gateway_error(exc),
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)

        self._running = False
        self._ws = None
        self._session = None

    async def stop(self) -> None:
        """Stop the gateway connection."""
        self._running = False
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    async def _handle_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        event_type = event.get("type")

        # Fast reconnect URL cache
        if event_type == "reconnect_url":
            url = _safe_ws_url(str(event.get("url") or ""))
            if url:
                self._reconnect_url = url
            elif event.get("url"):
                logger.warning("ignored an unsafe gateway reconnect URL")
            return

        # Handle ping frame from gateway
        if event_type == "ping":
            pong: dict[str, Any] = {"type": "pong"}
            if "id" in event:
                pong["reply_to"] = event["id"]
            if self._ws and not self._ws.closed:
                with suppress(Exception):
                    await self._ws.send_json(pong)
            return

        if event_type == "user_typing":
            # Slack only sends typing to user sessions, never to bot apps.
            # Ping police warns people before they re-ping a whole group.
            await ping_police.on_typing(event)
            return

        if event_type != "message":
            return

        # Track group pings before the filters below drop bot posts and
        # boi's own messages: those can ping a group too.
        ping_police.note_message(event)

        subtype = event.get("subtype")
        if subtype and subtype != "file_share":
            return

        # Ignore other bots and loopbacks between identities
        if event.get("bot_id"):
            return

        sender_id = event.get("user")
        if not sender_id or sender_id == self.user_id or (runtime.bot_user_id and sender_id == runtime.bot_user_id):
            return
        if is_banned(sender_id):
            return

        # Message deduplication
        msg_ts = event.get("ts")
        if msg_ts:
            if msg_ts in self._seen_ts:
                return
            self._seen_ts.add(msg_ts)
            self._seen_order.append(msg_ts)
            if len(self._seen_order) > 1000:
                old = self._seen_order.popleft()
                self._seen_ts.discard(old)

        channel = event.get("channel") or ""
        text = (event.get("text") or "").strip()
        if control_channel.is_control_channel(channel):
            # The bot app owns every message in the private control room.
            return
        if has_owner_signature(text) and sender_id == runtime.settings.owner_user_id:
            return
        if is_ignored_message(text):
            return
        is_dm = channel.startswith("D")
        is_mpim = (event.get("channel_type") or "") == "mpim"
        is_mention = bool(self.user_id and f"<@{self.user_id}>" in text)
        thread_ts = event.get("thread_ts")
        root_ts = thread_ts or event.get("ts")
        # DMs and group DMs stay flat unless the message itself is in a thread.
        # Channel mentions reply in a thread.
        reply_thread_ts = (
            None if (is_dm or is_mpim) and not thread_ts else root_ts
        )

        # A standing opt-out covers every identity, not just the bot app: boi
        # answering a muted person is still that person being bothered.
        db = runtime.db
        if not is_dm and not is_mpim and mutes.is_muted(db, channel, thread_ts):
            if not is_mention:
                return
            mutes.unmute(db, channel, thread_ts)
            logger.info("unmuted %s after boi was mentioned", thread_ts or channel)
        if db is not None and db.is_opted_out(sender_id) is True:
            if not asks_to_come_back(text):
                return
            db.opt_in(sender_id)
            logger.info("opt-out cleared for %s via boi", sender_id)
            if self.user_client:
                with suppress(Exception):
                    await self.user_client.chat_postMessage(
                        channel=channel,
                        text="back. i'll stay out of the way unless you ask.",
                        thread_ts=reply_thread_ts,
                        unfurl_links=False,
                        unfurl_media=False,
                    )
            return

        settings = runtime.settings
        # "boi stop" / "@boi cancel" / a bare "stop" in a DM or busy thread
        # cancels the running turn, like `/nugget stop` does for the bot app.
        stop_kind = stop_request_kind(
            text,
            bot_user_id=runtime.bot_user_id or "",
            assistant_user_id=self.user_id or "",
        )
        if stop_kind is not None:
            # Stops addressed to the bot app ("chicen stop", "@bot stop") are
            # handled by the app's own message listener; boi only claims the
            # ones aimed at it, plus bare stops in DMs and threads.
            boi_addressed = is_mention or bool(BOI_RE.search(text))
            if is_dm or (thread_ts and stop_kind == "bare") or (
                stop_kind == "addressed" and boi_addressed
            ):
                from bot.features.stop import claim_stop

                if not claim_stop(event):
                    return
                is_admin = (
                    sender_id == settings.owner_user_id or settings.is_admin(sender_id)
                )
                cancelled = registry.cancel_for(
                    channel_id=channel,
                    thread_ts=thread_ts,
                    user_id=sender_id,
                    is_admin=is_admin,
                )
                if cancelled:
                    noun = "turn" if cancelled == 1 else "turns"
                    logger.info(
                        "stop message cancelled %s %s in %s", cancelled, noun, channel
                    )
                    if is_dm and self.user_client:
                        with suppress(Exception):
                            await self.user_client.chat_postMessage(
                                channel=channel,
                                text=f"_stopped {cancelled} {noun}._",
                                unfurl_links=False,
                                unfurl_media=False,
                            )
                    elif runtime.client is not None:
                        with suppress(Exception):
                            await runtime.client.chat_postEphemeral(
                                channel=channel,
                                user=sender_id,
                                text=f"stopped {cancelled} {noun}.",
                            )
                if cancelled or is_dm or stop_kind == "addressed":
                    return
        # If bot account was explicitly tagged, let the bot account handle it
        if runtime.bot_user_id and f"<@{runtime.bot_user_id}>" in text:
            return

        if not (is_dm or is_mention):
            followup_lines = await self._thread_followup(event, is_mpim=is_mpim)
            if followup_lines is None:
                return
            followup = True
        else:
            followup = False
            followup_lines = None

        # Permission check
        if is_dm:
            allowed = sender_id == settings.owner_user_id or (
                settings.ai_allow_admins and settings.is_admin(sender_id)
            )
            if not allowed:
                return
        elif not is_mpim and not settings.ai_allowed(channel):
            return

        if runtime.agent is None or not settings.ai_enabled:
            return

        if not await self._claim(channel, msg_ts):
            return

        retry = user_retry_after(sender_id)
        if retry:
            # A follow-up that trips the rate limit just stays quiet, like the
            # bot app does; only asked-for replies get the nudge.
            if not followup and self.user_client:
                with suppress(Exception):
                    await self.user_client.chat_postMessage(
                        channel=channel,
                        text=f"slow down a lil, try again in {retry}s :3",
                        thread_ts=reply_thread_ts,
                        unfurl_links=False,
                        unfurl_media=False,
                    )
            return

        images = await fetch_slack_images(event, self.token, cookie=self.cookie)
        voice_transcripts = await transcribe_slack_audio(
            event, self.token, settings, cookie=self.cookie
        )
        clean_text = incoming_text(
            message_text(event),
            bot_user_id=runtime.bot_user_id or "",
            assistant_user_id=self.user_id or runtime.user_id or "",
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
        if not clean_text and not images:
            return
        if asks_to_be_left_alone(clean_text):
            # Mirror the bot app: "leave me alone" is a standing request.
            if runtime.db is not None:
                runtime.db.opt_out(sender_id, source="asked")
                logger.info("standing opt-out recorded for %s via boi", sender_id)
            if is_dm and self.user_client:
                with suppress(Exception):
                    await self.user_client.chat_postMessage(
                        channel=channel,
                        text="ok. i'll leave you alone. `/nugget unmute` when you want me back.",
                        thread_ts=reply_thread_ts,
                        unfurl_links=False,
                        unfurl_media=False,
                    )
            return
        if asks_for_silence(clean_text):
            return

        trigger = "dm" if is_dm else ("mpim_mention" if is_mpim else "mention")
        if followup:
            trigger = "thread_followup"
        if is_dm:
            conv_key = f"user_dm:{sender_id}"
        elif is_mpim:
            conv_key = f"user_mpim:{channel}"
        else:
            conv_key = f"user_ch:{channel}:{root_ts}"

        context_lines = followup_lines
        if context_lines is None and not is_dm:
            # Mentions can be one word ("advice?"), so hand the model the
            # messages they are answering.
            read, _humans, _last = await conversation_lines(
                self.user_client,
                channel,
                thread_ts=thread_ts,
                current_ts=event.get("ts"),
                agent_user_id=self.user_id or runtime.user_id or "",
                agent_name=assistant_name(runtime.settings, runtime.db),
                limit=20 if thread_ts else 12,
                keep=4,
            )
            context_lines = read
        context = "\n".join((context_lines or [])[-4:])
        turn_meta: dict[str, Any] = {}
        try:
            async with (
                runtime.lock(conv_key),
                self.typing(channel, thread_ts=reply_thread_ts),
            ):
                answer = await run_turn(
                    conv_key,
                    runtime.agent.reply(
                        conversation=conv_key,
                        user_id=sender_id,
                        text=clean_text,
                        channel_id=channel,
                        thread_ts=reply_thread_ts,
                        is_dm=is_dm,
                        is_mpim=is_mpim,
                        trigger=trigger,
                        jev="",
                        images=images,
                        context=context,
                        public_veto=bool(not is_dm and not is_mpim),
                        safety_review=not is_dm,
                        client=self.user_client,
                        message_ts=event.get("ts"),
                        meta=turn_meta,
                    ),
                    user_id=sender_id,
                    channel_id=channel,
                    thread_ts=reply_thread_ts,
                )
        # `/nugget stop` cancels only the turn, so swallowing that is the point.
        except asyncio.CancelledError:  # NOSONAR python:S7497
            logger.info("boi turn cancelled in %s", conv_key)
            await self._release(channel, msg_ts)
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the gateway itself is shutting down
            return
        except Exception:
            logger.exception("user gateway agent turn failed")
            # A follow-up nobody tagged us in just stays quiet.
            answer = "" if followup else TURN_FAILED_OPERATOR if is_dm else TURN_FAILED

        reaction = turn_meta.get("reaction")
        silent = not answer or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}
        if silent and not reaction:
            await self._release(channel, msg_ts)
            return

        if not is_dm and runtime.db and root_ts:
            runtime.db.mark_thread(channel, root_ts, owner="user")

        if self.user_client and not silent:
            max_fragments, delay = chunk_options(runtime.settings)
            chunks = chat_chunks(
                disarm_broadcasts(format_mrkdwn(answer)),
                max_fragments=max_fragments,
            )
            for index, chunk in enumerate(chunks):
                delivered = None
                if not is_dm:
                    # Channels and group DMs are delivered by the bot app under
                    # Boi's name and avatar. The user client is the fallback for
                    # places the app cannot reach.
                    delivered = await post_as_boi(
                        runtime.client,
                        channel,
                        chunk,
                        thread_ts=reply_thread_ts,
                    )
                if delivered is None:
                    try:
                        delivered = await self.user_client.chat_postMessage(
                            channel=channel,
                            text=chunk,
                            thread_ts=reply_thread_ts,
                            unfurl_links=False,
                            unfurl_media=False,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "failed to post user reply to %s: %s", channel, exc
                        )
                if delivered is not None and index + 1 < len(chunks) and delay > 0:
                    await asyncio.sleep(delay)
        if reaction != CLAIM_EMOJI:  # otherwise the claim is the reply
            await self._release(channel, msg_ts)
        if followup and thread_ts:
            _last_thread[(channel, thread_ts)] = time.monotonic()
            _prune_tracking()

    async def _thread_followup(
        self, event: dict[str, Any], *, is_mpim: bool
    ) -> list[str] | None:
        """Keep an unmentioned thread reply flowing after boi already answered.

        Returns the thread's recent lines when the message reads as addressed to
        boi, or None when it should stay quiet. This mirrors the bot app's
        `_handle_thread_continuation`, which only ever looks at its own threads.
        """
        settings = runtime.settings
        channel = event.get("channel") or ""
        thread_ts = event.get("thread_ts")
        ts = event.get("ts")
        text = (event.get("text") or "").strip()
        if not channel or not thread_ts or not ts or thread_ts == ts or not text:
            return None
        if is_mpim:
            return None  # group DMs stay mention-only
        if not settings.ai_allowed(channel):
            return None
        db = runtime.db
        if db is None or not db.is_thread(channel, thread_ts, owner="user"):
            return None
        if db.kv_get("config:thread_followups") == "false":
            return None
        lines, humans, boi_last = await conversation_lines(
            self.user_client,
            channel,
            thread_ts=thread_ts,
            current_ts=ts,
            agent_user_id=self.user_id or runtime.user_id or "",
        )
        named = _looks_named(text)
        if (
            not boi_last
            and not named
            and db.is_thread(channel, thread_ts, owner="bot")
        ):
            # The bot app spoke last in a thread both identities joined, so the
            # follow-up belongs to it instead of doubling up.
            return None
        if not looks_like_followup(
            text=text,
            bot_last=boi_last,
            humans=humans,
            has_images=bool(event.get("files")),
            named=named,
        ):
            return None
        cooldown = settings.ai_thread_cooldown
        key = (channel, thread_ts)
        if (
            isinstance(cooldown, (int, float))
            and cooldown > 0
            and not named
            and time.monotonic() - _last_thread.get(key, _NEVER) < cooldown
        ):
            logger.info("boi thread followup cooled down in %s", channel)
            return None
        logger.info("boi following up in %s/%s", channel, thread_ts)
        return lines
