"""Optional sky check: aurora or a major meteor-shower peak, cloud permitting.

This is the no-astronomy-library half of noodle's sky alerts. It checks NOAA's
live Kp index and a short meteor-shower calendar, and skips overcast nights.
"""

from __future__ import annotations

import logging
from datetime import datetime

import httpx

from bot import weather
from bot.runtime import runtime
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

KP_URL = "https://services.swpc.noaa.gov/json/planetary_k_index_1m.json"
AURORA_KP = 6
OVERCAST = 75

METEOR_SHOWERS = [
    (1, 3, "quadrantids"),
    (4, 22, "lyrids"),
    (8, 12, "perseids"),
    (10, 21, "orionids"),
    (12, 14, "geminids"),
]


async def _kp() -> float | None:
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            response = await http.get(KP_URL)
            response.raise_for_status()
            data = response.json()
    except Exception:  # noqa: BLE001
        logger.debug("noaa kp fetch failed", exc_info=True)
        return None
    if not isinstance(data, list):
        return None
    for row in reversed(data):
        if not isinstance(row, dict):
            continue
        for key in ("kp_index", "estimated_kp", "kp"):
            try:
                return float(row[key])
            except (KeyError, TypeError, ValueError):
                continue
    return None


def _meteor_today() -> str | None:
    now = datetime.now(tzinfo())
    for month, day, name in METEOR_SHOWERS:
        if now.month == month and abs(now.day - day) <= 1:
            return name
    return None


async def build_sky() -> str | None:
    sunset, cloud = await weather.sunset_cloud()
    if cloud is not None and cloud >= OVERCAST:
        return None
    lines = []
    meteor = _meteor_today()
    if meteor:
        lines.append(f"the {meteor} meteor shower peaks around now")
    kp = await _kp()
    if kp is not None and kp >= AURORA_KP:
        lines.append(f"noaa shows Kp {kp:g}, so an aurora is possible")
    if not lines:
        return None
    if sunset:
        lines.append(f"sunset around {sunset}, cloud cover {cloud if cloud is not None else '?'}%")
    else:
        lines.append(f"cloud cover {cloud if cloud is not None else '?'}%")
    return " · ".join(lines) + " — worth a look outside."


async def cmd_sky(ack, command, client) -> None:
    from bot.slack_api import post_ephemeral

    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    text = await build_sky()
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        text or "nothing special in the sky check right now.",
    )


__all__ = ["AURORA_KP", "OVERCAST", "build_sky", "cmd_sky"]
