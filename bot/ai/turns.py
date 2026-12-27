"""Track in-flight agent turns so a person can stop one.

Slack handlers await the model for a long time. A small registry keyed by the
same conversation string the agent uses gives ``/nugget stop`` something to
cancel, without threading a task object through every feature module.

The registry is process-global on purpose: one bot process owns one database
and one set of socket connections. It is cleared on restart, which is correct
because there is nothing left to cancel.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Coroutine

logger = logging.getLogger(__name__)

# Said when a turn dies outside the agent's own error handling.
TURN_FAILED = "something broke on my end, so that one didn't go through. try again in a bit."
TURN_FAILED_OPERATOR = (
    "something broke on my end, so that one didn't go through. the traceback is in my "
    "logs, and `/nugget doctor` checks the usual suspects."
)


@dataclass
class ActiveTurn:
    conversation: str
    task: asyncio.Task[Any]
    user_id: str
    channel_id: str
    thread_ts: str | None = None
    started_at: float = field(default_factory=time.monotonic)


class TurnRegistry:
    """The active turn per conversation."""

    def __init__(self) -> None:
        self._turns: dict[str, ActiveTurn] = {}

    # Hard bound on tracked turns; finished turns are dropped lazily, so a
    # burst of one-off conversations cannot grow the registry forever.
    _MAX_TRACKED = 512

    def register(
        self,
        conversation: str,
        task: asyncio.Task[Any],
        *,
        user_id: str,
        channel_id: str,
        thread_ts: str | None,
    ) -> ActiveTurn:
        if len(self._turns) >= self._MAX_TRACKED:
            for key, turn in list(self._turns.items()):
                if turn.task.done():
                    self._turns.pop(key, None)
        existing = self._turns.get(conversation)
        if existing is not None and not existing.task.done():
            # The per-conversation lock normally prevents this. If it happens
            # anyway, keep the newest task and let the old one finish untracked.
            logger.warning("turn registry: replacing an active turn in %s", conversation)
        turn = ActiveTurn(
            conversation=conversation,
            task=task,
            user_id=user_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
        )
        self._turns[conversation] = turn
        return turn

    def unregister(self, conversation: str, task: asyncio.Task[Any]) -> None:
        current = self._turns.get(conversation)
        if current is not None and current.task is task:
            self._turns.pop(conversation, None)

    def get(self, conversation: str) -> ActiveTurn | None:
        turn = self._turns.get(conversation)
        if turn is not None and turn.task.done():
            self._turns.pop(conversation, None)
            return None
        return turn

    def all(self) -> list[ActiveTurn]:
        for key, turn in list(self._turns.items()):
            if turn.task.done():
                self._turns.pop(key, None)
        return list(self._turns.values())

    def cancel_conversation(
        self, conversation: str, *, user_id: str | None = None, is_admin: bool = False
    ) -> bool:
        turn = self.get(conversation)
        if turn is None:
            return False
        if not is_admin and user_id and turn.user_id != user_id:
            return False
        if not is_admin and not user_id:
            return False
        turn.task.cancel()
        logger.info("cancelled turn in %s for %s", conversation, turn.user_id)
        return True

    def cancel_for(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        user_id: str,
        is_admin: bool = False,
    ) -> int:
        """Cancel the caller's turn in this thread, or any matching turn for an admin.

        A channel-root invocation (no ``thread_ts``) targets every thread in the
        channel, but a non-admin only ever cancels their own turns. Matching on
        where the turn runs instead of its key covers DMs, group DMs, the control
        channel and Boi's turns, which all use different key shapes.
        """
        keys = [
            key
            for key, turn in self._turns.items()
            if turn.channel_id == channel_id
            and (not thread_ts or turn.thread_ts == thread_ts)
        ]
        if not keys and channel_id.startswith("D") and not thread_ts:
            # The app and Boi have different DM channels with the same person.
            # Match the separator too: ``dm:U1`` must not also match ``dm:U10``.
            prefixes = (f"dm:{user_id}", f"user_dm:{user_id}")
            keys = [
                key
                for key in self._turns
                if key in prefixes or key.startswith(tuple(f"{p}:" for p in prefixes))
            ]
        cancelled = 0
        for key in keys:
            if self.cancel_conversation(key, user_id=user_id, is_admin=is_admin):
                cancelled += 1
        return cancelled

    def cancel_user(self, user_id: str) -> int:
        """Cancel every turn started by one person (App Home stop button)."""
        cancelled = 0
        for key, turn in list(self._turns.items()):
            if turn.user_id == user_id and not turn.task.done():
                turn.task.cancel()
                cancelled += 1
                logger.info("cancelled turn in %s for %s", key, user_id)
        return cancelled

    def reset(self) -> None:
        """Test helper: forget every turn without cancelling anything."""
        self._turns.clear()


registry = TurnRegistry()


async def run_turn(
    conversation: str,
    awaitable: Coroutine[Any, Any, Any],
    *,
    user_id: str,
    channel_id: str,
    thread_ts: str | None = None,
) -> Any:
    """Run one agent call as a cancellable task and keep the registry honest."""
    task = asyncio.ensure_future(awaitable)
    registry.register(
        conversation,
        task,
        user_id=user_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
    )
    try:
        return await task
    finally:
        registry.unregister(conversation, task)


__all__ = [
    "ActiveTurn",
    "TURN_FAILED",
    "TURN_FAILED_OPERATOR",
    "TurnRegistry",
    "registry",
    "run_turn",
]
