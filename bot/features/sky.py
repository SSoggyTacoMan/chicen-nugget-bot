"""Optional sky check: aurora or a major meteor-shower peak, cloud permitting.

This is the no-astronomy-library half of noodle's sky alerts. It checks NOAA's
live Kp index and a short meteor-shower calendar, and skips overcast nights.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx

from bot import weather
from bot.runtime import runtime
from bot.slack_api import fetch_json_capped
from bot.utils.text import escape_mrkdwn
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


async def _planetary_facts() -> list[str]:
    """Optional conjunction check; needs the astronomy-engine dependency."""
    db = runtime.db
    if db is None or str(db.kv_get("config:sky_planets") or "").lower() not in {"1", "true", "on", "yes"}:
        return []
    try:
        import astronomy as ast
    except ImportError:
        return []
    data = await weather.current()
    if not data or not data.get("sunset") or data.get("latitude") is None:
        return []
    try:
        sunset = datetime.fromisoformat(str(data["sunset"]))
    except ValueError:
        return []
    if sunset.tzinfo is None:
        sunset = sunset.replace(tzinfo=timezone.utc)
    observer = ast.Observer(float(data["latitude"]), float(data["longitude"]), 0)
    j2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
    bodies = [ast.Body.Moon, ast.Body.Mercury, ast.Body.Venus, ast.Body.Mars, ast.Body.Jupiter, ast.Body.Saturn]
    samples: list[tuple[dict, dict]] = []
    for minutes in (45, 90, 150, 210):
        when = sunset + timedelta(minutes=minutes)
        t = ast.Time((when - j2000).total_seconds() / 86400)
        pos = {}
        for body in bodies:
            eq = ast.Equator(body, t, observer, True, True)
            hor = ast.Horizon(t, observer, eq.ra, eq.dec, ast.Refraction.Normal)
            pos[body] = (eq.vec, hor.altitude)
        samples.append((pos, {}))
    best = None
    for i, a in enumerate(bodies):
        for b in bodies[i + 1:]:
            for pos, _ in samples:
                (va, alta), (vb, altb) = pos[a], pos[b]
                if min(alta, altb) < 10:
                    continue
                sep = ast.AngleBetween(va, vb)
                if best is None or sep < best[0]:
                    best = (sep, a, b)
    if best is None or best[0] > 3:
        return []
    sep, a, b = best
    return [f"{a.name.lower()} and {b.name.lower()} are about {sep:.0f}° apart after sunset"]


async def _kp() -> float | None:
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            status, data = await fetch_json_capped(http, KP_URL)
            if status != 200 or not isinstance(data, list):
                logger.debug("noaa kp fetch failed: HTTP %s", status)
                return None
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
    lines.extend(await _planetary_facts())
    if not lines:
        return None
    if sunset:
        lines.append(f"sunset around {sunset}, cloud cover {cloud if cloud is not None else '?'}%")
    else:
        lines.append(f"cloud cover {cloud if cloud is not None else '?'}%")
    # meteor/planet names come from external APIs; escape before posting
    lines = [escape_mrkdwn(line) for line in lines]
    return " · ".join(lines) + " — worth a look outside."


async def cmd_sky(ack, command, client) -> None:
    from bot.slack_api import post_ephemeral

    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != runtime.settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can trigger the sky check.")
        return
    text = await build_sky()
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        text or "nothing special in the sky check right now.",
    )


__all__ = ["AURORA_KP", "OVERCAST", "build_sky", "cmd_sky"]
