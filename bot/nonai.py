"""Settings for canned, non-AI chat posts (currently the UNSUBSCRIBE gag).

Two runtime keys, both editable from App Home or `/nugget config`:

- ``config:unsubscribe_gag``: ``follow`` (the default when unset) answers a bare
  UNSUBSCRIBE only where ambient replies are allowed, ``on`` answers it in every
  channel the bot is in, ``off`` never answers it.
- ``config:nonai_identity``: who canned posts appear as. ``bot`` is the app's own
  name and avatar (the default), ``boi`` borrows Boi's name and avatar through
  the same bot-app delivery that chat replies use.
"""

from __future__ import annotations

from typing import Any

from bot import ambient
from bot.boi_delivery import post_as_boi
from bot.config import Settings
from bot.db import Database
from bot.slack_api import post

GAG_KEY = "config:unsubscribe_gag"
IDENTITY_KEY = "config:nonai_identity"

GAG_MODES: tuple[tuple[str, str], ...] = (
    ("follow", "follow ambient (default)"),
    ("on", "on everywhere"),
    ("off", "off"),
)
IDENTITIES: tuple[tuple[str, str], ...] = (
    ("bot", "the bot app"),
    ("boi", "Boi"),
)

_GAG_ALIASES = {
    "follow": "follow",
    "ambient": "follow",
    "default": "follow",
    "on": "on",
    "true": "on",
    "yes": "on",
    "enable": "on",
    "enabled": "on",
    "1": "on",
    "off": "off",
    "false": "off",
    "no": "off",
    "disable": "off",
    "disabled": "off",
    "0": "off",
}
_IDENTITY_ALIASES = {"bot": "bot", "app": "bot", "default": "bot", "boi": "boi"}


def normalize_gag(value: str | None) -> str | None:
    return _GAG_ALIASES.get((value or "").strip().lower())


def normalize_identity(value: str | None) -> str | None:
    return _IDENTITY_ALIASES.get((value or "").strip().lower())


def gag_mode(db: Database | None) -> str:
    raw = db.kv_get(GAG_KEY) if db is not None else None
    return (normalize_gag(raw) if isinstance(raw, str) else None) or "follow"


def identity(db: Database | None) -> str:
    raw = db.kv_get(IDENTITY_KEY) if db is not None else None
    return (normalize_identity(raw) if isinstance(raw, str) else None) or "bot"


def gag_allowed(settings: Settings, db: Database | None, channel_id: str | None) -> bool:
    """May the UNSUBSCRIBE gag answer in this channel?"""
    if not channel_id:
        return False
    mode = gag_mode(db)
    if mode == "off":
        return False
    if mode == "on":
        return True
    return ambient.allowed(settings, db, channel_id)


async def post_canned(
    client: Any,
    channel: str,
    text: str,
    *,
    thread_ts: str | None = None,
) -> dict[str, Any] | None:
    """Post a non-AI message under the configured identity."""
    from bot.runtime import runtime

    if identity(runtime.db) == "boi":
        return await post_as_boi(client, channel, text, thread_ts=thread_ts)
    return await post(client, channel, text, thread_ts=thread_ts)
