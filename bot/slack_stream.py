"""Opt-in Slack native streaming for long owner/admin turns.

Slack's streaming API is still sharp-edged: a stream can expire before the final
text arrives. This wrapper therefore treats streaming as a presentation layer,
not a delivery guarantee. If start or stop fails, or the answer is longer than a
stream can hold, the caller posts it normally; the placeholder is deleted first
so the user never sees it twice.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from bot.runtime import runtime
from bot.utils.text import disarm_broadcasts, format_mrkdwn

logger = logging.getLogger(__name__)

MAX_STREAM_CHARS = 12_000
STEP_INTERVAL = 1.2


def stream_enabled(
    db: Any,
    settings: Any,
    *,
    user_id: str,
    trigger: str,
    secret: Any,
    thread_ts: str | None,
) -> bool:
    if secret is not None or not thread_ts:
        return False
    if getattr(runtime, "user_id", ""):
        # chat.startStream cannot display Boi's name/avatar; use the normal
        # post path so the visible identity stays consistent.
        return False
    if trigger in {"ambient", "thread_followup"}:
        return False
    if not (
        user_id == getattr(settings, "owner_user_id", "")
        or getattr(settings, "is_admin", lambda _user: False)(user_id)
    ):
        return False
    raw = db.kv_get("config:stream_replies") if db is not None else None
    return str(raw or "").strip().lower() in {"1", "true", "on", "yes"}


class ReplySurface:
    """A stream that behaves enough like ProgressReporter to swap in."""

    def __init__(
        self,
        client: Any,
        channel: str,
        thread_ts: str | None,
        *,
        enabled: bool,
        recipient_team_id: str = "",
        recipient_user_id: str = "",
    ) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.recipient_team_id = recipient_team_id
        self.recipient_user_id = recipient_user_id
        self.enabled = bool(enabled and thread_ts)
        self.started = False
        self.finished = False
        self.ts: str | None = None
        self._last_step = 0.0
        self._streamed = False

    async def start(self) -> bool:
        if not self.enabled or self.started:
            return self.started
        try:
            extra: dict[str, str] = {}
            if self.recipient_team_id:
                extra["recipient_team_id"] = self.recipient_team_id
            if self.recipient_user_id:
                extra["recipient_user_id"] = self.recipient_user_id
            response = await self.client.chat_startStream(
                channel=self.channel,
                thread_ts=str(self.thread_ts),
                **extra,
            )
        except Exception:  # noqa: BLE001 - fall back to a normal post
            logger.info("native streaming is unavailable; using a normal reply", exc_info=True)
            self.enabled = False
            return False
        ts = response.get("ts") if hasattr(response, "get") else None
        self.ts = str(ts) if ts else None
        self.started = bool(self.ts)
        if not self.started:
            self.enabled = False
        return self.started

    async def step(self, label: str, *, final: bool = False) -> None:
        if not self.started or not self.ts:
            return
        now = time.monotonic()
        if now - self._last_step < STEP_INTERVAL:
            return
        self._last_step = now
        try:
            await self.client.chat_appendStream(
                channel=self.channel,
                ts=self.ts,
                markdown_text=f"_{label}…_\n",
            )
        except Exception:  # noqa: BLE001 - the final answer still matters
            logger.debug("stream append failed", exc_info=True)

    async def finish(self, text: str | None = None) -> bool:
        """Stop the stream with the answer. Return True when it was delivered."""
        if self.finished:
            return self._streamed
        self.finished = True
        if not self.started or not self.ts:
            return False
        # Same transform as the normal post path: a streamed answer is still
        # model output, so broadcast mentions must be disarmed before Slack
        # renders the final markdown_text.
        body = disarm_broadcasts(format_mrkdwn((text or "").strip()))
        if not body:
            # A no-reply or cancelled turn should remove the placeholder, not
            # leave a "_done._" message in the channel.
            self._streamed = await self._discard()
            return self._streamed
        if len(body) > MAX_STREAM_CHARS:
            # Cutting it here would drop the end of the answer without a word.
            # The normal path splits it into messages instead.
            logger.info("answer is too long to stream; using a normal reply")
            await self._discard()
            return False
        try:
            extra: dict[str, str] = {}
            if self.recipient_team_id:
                extra["recipient_team_id"] = self.recipient_team_id
            if self.recipient_user_id:
                extra["recipient_user_id"] = self.recipient_user_id
            await self.client.chat_stopStream(
                channel=self.channel,
                ts=self.ts,
                markdown_text=body,
                **extra,
            )
            self._streamed = True
            return True
        except Exception:  # noqa: BLE001 - the caller will post normally
            logger.warning("stream stop failed; falling back to a normal post", exc_info=True)
            await self._discard()
            return False

    async def _discard(self) -> bool:
        try:
            await self.client.chat_delete(channel=self.channel, ts=self.ts)
            return True
        except Exception:  # noqa: BLE001 - a leftover placeholder is cosmetic
            logger.debug("could not delete the stream placeholder", exc_info=True)
            return False

    async def abort(self) -> None:
        if self.started and not self.finished:
            await self.finish("")


__all__ = ["MAX_STREAM_CHARS", "ReplySurface", "stream_enabled"]
