"""Optional Hackatime total-hours watcher.

Hackatime's stats endpoint exposes total seconds. This watches the all-time
total and DMs the owner when another full hour is crossed. It is total time,
not per-project milestones; the per-project API is not public here.
"""

from __future__ import annotations

import json
import logging
import time
from urllib.parse import quote

import httpx

from bot.runtime import runtime

# Cap the stats response body (a JSON int should be a few hundred bytes).
MAX_RESPONSE_BYTES = 256 * 1024
from bot.slack_api import _download_capped, post, post_ephemeral

logger = logging.getLogger(__name__)

INTERVAL = 3600
SEEN_KEY = "cache:hackatime_hours"
_last_check = 0.0


def _enabled(db) -> bool:
    return str(db.kv_get("config:hackatime_watch") or "").strip().lower() in {
        "1", "true", "on", "yes"
    }


async def total_seconds() -> int | None:
    settings = runtime.settings
    username = str(
        (runtime.db.kv_get("config:github_username") if runtime.db else None)
        or getattr(settings, "github_username", "")
        or ""
    ).strip()
    if not username:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            # stream with a byte cap: a broken endpoint must not load a huge
            # body into memory
            status, body, _headers = await _download_capped(
                http,
                f"https://hackatime.hackclub.com/api/v1/users/{quote(username, safe='')}/stats",
                MAX_RESPONSE_BYTES,
            )
            if status != 200 or body is None:
                return None
            data = (json.loads(body) or {}).get("data") or {}
    except Exception:  # noqa: BLE001
        logger.warning("hackatime watch fetch failed", exc_info=True)
        return None
    value = data.get("total_seconds")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def check() -> int | None:
    """Return the new whole-hour total, or None when there is no new milestone."""
    db = runtime.db
    if db is None:
        return None
    seconds = await total_seconds()
    if seconds is None:
        return None
    hours = seconds // 3600
    raw = db.kv_get(SEEN_KEY)
    if raw is None:
        db.kv_set(SEEN_KEY, str(hours))
        return None
    try:
        before = int(raw)
    except (TypeError, ValueError):
        before = 0
    if hours > before:
        db.kv_set(SEEN_KEY, str(hours))
        return hours
    return None


async def tick() -> None:
    global _last_check
    db = runtime.db
    if db is None or not _enabled(db):
        return
    try:
        interval = max(300, int(db.kv_get("config:hackatime_interval") or INTERVAL))
    except (TypeError, ValueError):
        interval = INTERVAL
    now = time.monotonic()
    if now - _last_check < interval:
        return
    _last_check = now
    hours = await check()
    if hours is None:
        return
    owner = getattr(runtime.settings, "owner_user_id", "")
    client = runtime.user_client or runtime.client
    if owner and client is not None:
        await post(client, owner, f"hackatime: you've now logged *{hours}h* total.")


async def cmd_hackatime(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can check the Hackatime watcher.")
        return
    seconds = await total_seconds()
    if seconds is None:
        await post_ephemeral(client, channel_id, user_id, "couldn't read Hackatime totals (set a username or check the API).")
        return
    await post_ephemeral(client, channel_id, user_id, f"hackatime total: *{seconds // 3600}h*.")


__all__ = ["check", "cmd_hackatime", "tick", "total_seconds"]
