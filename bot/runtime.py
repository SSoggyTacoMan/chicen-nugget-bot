"""Shared runtime state, filled in once at startup.

Handlers live in small modules and reach for this instead of threading the
whole app through every function signature.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from slack_sdk.web.async_client import AsyncWebClient

from bot.config import Settings, settings as default_settings
from bot.db import Database

if TYPE_CHECKING:  # pragma: no cover
    from bot.ai.agent import Agent
    from bot.ai.budget import Budget
    from bot.ai.gate import Gate
    from bot.ai.limits import RateLimiter
    from slack_bolt.async_app import AsyncApp


@dataclass
class Runtime:
    settings: Settings = default_settings
    db: Database | None = None
    app: "AsyncApp | None" = None
    client: AsyncWebClient | None = None
    user_client: AsyncWebClient | None = None
    owner_client: AsyncWebClient | None = None
    bot_user_id: str = ""
    bot_id: str = ""
    team_id: str = ""
    user_id: str = ""
    owner_user_id: str = ""
    user_gateway: Any | None = None
    agent: "Agent | None" = None
    gate: "Gate | None" = None
    budget: "Budget | None" = None
    ai_limiter: "RateLimiter | None" = None
    ai_global_limiter: "RateLimiter | None" = None
    # Fixed pool of striped locks: one lock per conversation would grow the
    # dict forever, and sweeping unlocked entries could break mutual exclusion
    # for a coroutine still holding a swept reference. A stripe pool is
    # bounded and race-free; collisions just serialize two conversations.
    locks: tuple[asyncio.Lock, ...] = field(
        default_factory=lambda: tuple(asyncio.Lock() for _ in range(_LOCK_STRIPES))
    )
    started_at: float = 0.0

    def lock(self, key: str) -> asyncio.Lock:
        return self.locks[hash(key) % len(self.locks)]


# Stripe count for Runtime.locks (module level: class bodies can't see their
# own names inside lambdas).
_LOCK_STRIPES = 256

runtime = Runtime()
