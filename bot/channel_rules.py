"""Where an unprompted channel feature may act: a mode plus a blocklist.

Each feature that speaks up without being asked (the user group thread guard,
the thread helper) has its own two runtime settings:

- ``config:<feature>``: ``follow`` (default) acts only where ambient replies
  are allowed, the same whitelist as ``/nugget config ambient_channels``;
  ``true``/``on`` acts in every channel the bot is in; ``false``/``off`` never.
- ``config:<feature>_blocked``: comma-separated channel ids it never acts in.

The blocklist applies in every mode, so it works on its own (``on`` plus a
blocklist means "everywhere except") or mixed with the whitelist (``follow``
plus a blocklist means "whitelisted channels, minus these"). DMs and group DMs
are never channels here.
"""

from __future__ import annotations

from typing import Any

from bot import ambient

FOLLOW = "follow"
ON = "on"
OFF = "off"

_ON_WORDS = frozenset({"true", "on", "yes", "enable", "enabled", "1", "everywhere", "all", "*"})
_OFF_WORDS = frozenset({"false", "off", "no", "disable", "disabled", "0", "none"})


def mode(db: Any, feature: str) -> str:
    raw = db.kv_get(f"config:{feature}") if db is not None else None
    value = (raw or "").strip().lower() if isinstance(raw, str) else ""
    if value in _ON_WORDS:
        return ON
    if value in _OFF_WORDS:
        return OFF
    return FOLLOW


def blocked(db: Any, feature: str) -> frozenset[str]:
    raw = db.kv_get(f"config:{feature}_blocked") if db is not None else None
    if not isinstance(raw, str):
        return frozenset()
    return frozenset(part.strip().upper() for part in raw.split(",") if part.strip())


def allowed(settings: Any, db: Any, feature: str, channel_id: str | None) -> bool:
    """May ``feature`` act in this channel on its own?"""
    if not channel_id:
        return False
    current = mode(db, feature)
    if current == OFF:
        return False
    if channel_id.upper() in blocked(db, feature):
        return False
    if current == ON:
        return True
    return ambient.allowed(settings, db, channel_id)


def describe(settings: Any, db: Any, feature: str) -> str:
    current = mode(db, feature)
    if current == OFF:
        where = "off"
    elif current == ON:
        where = "every channel"
    else:
        where = f"ambient channels ({ambient.describe(settings, db)})"
    block = blocked(db, feature)
    if block and current != OFF:
        where += ", except " + ", ".join(f"<#{channel}>" for channel in sorted(block))
    return where


__all__ = ["FOLLOW", "OFF", "ON", "allowed", "blocked", "describe", "mode"]
