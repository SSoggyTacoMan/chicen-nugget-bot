"""One quiet status message for an agent turn that starts using tools.

Posting nothing during a long tool run feels broken; posting a line per tool is
noise. This keeps at most one temporary message per turn: it appears only after
the first tool call has been running for a short delay, is edited in place as
tools run, and is removed when the answer lands. A quick answer that never
touches a tool stays silent, even when model latency makes it slow.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from bot.boi_delivery import boi_customization
from bot.slack_api import post, update

logger = logging.getLogger(__name__)

DEFAULT_DELAY = 3.0

_LABELS = {
    "find_tools": "finding the right tool",
    "delegate": "looking into it",
    "get_weather": "checking the weather",
    "search_web": "searching the web",
    "fetch_url": "reading a page",
    "search_slack": "searching Slack",
    "get_channel_history": "reading the channel",
    "summarize_thread": "summarizing the thread",
    "lookup_user": "looking someone up",
    "fetch_user_avatar": "fetching a pfp",
    "lookup_channel": "looking a channel up",
    "remember": "saving that",
    "recall": "checking my memory",
    "search_memory": "searching my memory",
    "remind": "setting a reminder",
    "run_code": "running code",
    "sandbox": "working in the sandbox",
    "inspect_code": "reading the code",
    "clone_repo": "cloning the repo",
    "github_info": "checking GitHub",
    "github_write": "updating GitHub",
    "browser": "browsing the page",
    "generate_image": "making an image",
    "make_chart": "making a chart",
    "make_deck": "building a deck",
    "ocr_document": "reading the document",
    "google_calendar": "checking the calendar",
    "gmail": "checking mail",
    "google_drive": "checking Drive",
    "fetch_slack_message": "reading a message",
    "faq_lookup": "checking the FAQ",
    "message_stats": "counting messages",
    "now_playing": "checking what's playing",
    "music_stats": "checking listening stats",
    "on_this_day": "checking today in history",
    "canvas_read": "reading the canvas",
    "canvas_write": "updating the canvas",
    "skill_search": "finding a playbook",
    "skill_read": "reading a playbook",
    "submit_feedback": "saving feedback",
    "final_answer": "putting it together",
}


def progress_label(tool_name: str) -> str:
    """Human wording for a tool, safe to show in a channel."""
    name = (tool_name or "").strip().lower()
    if name in _LABELS:
        return _LABELS[name]
    if name.startswith("mcp_"):
        return "calling a connected tool"
    if name.startswith("mcp__"):
        return "calling a connected tool"
    return "working on it"


def progress_enabled(settings: Any, db: Any, trigger: str) -> bool:
    """Whether this kind of turn should show a status message."""
    if trigger in {"ambient", "thread_followup"}:
        return False
    raw = db.kv_get("config:progress_messages") if db is not None else None
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "off", "no"}


class ProgressReporter:
    """A single editable message, created after ``delay`` seconds of tool work."""

    def __init__(
        self,
        client: Any,
        channel: str,
        thread_ts: str | None,
        *,
        delay: float = DEFAULT_DELAY,
        enabled: bool = True,
    ) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.delay = max(0.0, float(delay))
        self.enabled = bool(enabled)
        self._label = "working on it"
        self._message_ts: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._finished = False
        self._started = False
        self._lock = asyncio.Lock()
        # chat.update calls are rate-limited per channel; throttle the status
        # line so a tool-heavy turn cannot hammer the API
        self._last_update = 0.0

    def start(self) -> None:
        """Mark the turn active without posting anything yet.

        The status timer starts with the first tool call, not with the turn, so
        a quick answer that never touches a tool never creates a message.
        """
        if self.enabled:
            self._started = True

    def _begin(self) -> None:
        if not self.enabled or not self._started:
            return
        if self._finished or self._message_ts or self._task is not None:
            return
        self._task = asyncio.create_task(self._show_later())

    def _text(self) -> str:
        return f":hourglass_flowing_sand: _{self._label}…_"

    async def _show_later(self) -> None:
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            display = await boi_customization(self.client)
            async with self._lock:
                if self._finished or self._message_ts:
                    return
                response = await post(
                    self.client,
                    self.channel,
                    self._text(),
                    thread_ts=self.thread_ts,
                    username=display.get("username"),
                    icon_url=display.get("icon_url"),
                )
                if response is None and display:
                    response = await post(
                        self.client,
                        self.channel,
                        self._text(),
                        thread_ts=self.thread_ts,
                    )
                ts = response.get("ts") if isinstance(response, dict) else None
                if ts:
                    self._message_ts = str(ts)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - progress must never break a turn
            logger.debug("progress message failed", exc_info=True)

    async def step(self, label: str, *, final: bool = False) -> None:
        """Update the status. ``final`` never creates the first message."""
        if not self.enabled:
            return
        self._label = (label or "working on it").strip() or "working on it"
        if self._finished:
            return
        if not final:
            self._begin()
            # keep the label current, but skip the API call when it just changed
            if time.monotonic() - self._last_update < 2.0:
                return
        if not self._message_ts:
            return
        async with self._lock:
            if not self._message_ts or self._finished:
                return
            self._last_update = time.monotonic()
            await update(self.client, self.channel, self._message_ts, self._text())

    async def finish(self, text: str | None = None) -> bool:
        self._finished = True
        if self._task is not None and not self._task.done():
            # Do not cancel a post that is already in flight: Slack may have
            # accepted the message, and the response (with its ts) is the only
            # way to delete it. Waiting for the lock lets that post finish;
            # a task still sleeping is cancelled before it can post.
            async with self._lock:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._task = None
        ts = self._message_ts
        self._message_ts = None
        if not ts:
            return False
        try:
            await self.client.chat_delete(channel=self.channel, ts=ts)
        except Exception:  # noqa: BLE001 - deletion is best effort
            logger.debug("could not delete progress message", exc_info=True)
        return False


__all__ = [
    "DEFAULT_DELAY",
    "ProgressReporter",
    "progress_enabled",
    "progress_label",
]
