"""Optional Last.fm now-playing and listening stats.

No OAuth: Last.fm's public API with an API key and username is enough, and
Spotify can scrobble into it. Everything degrades to "not configured" when the
two env values are absent.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from bot.runtime import runtime
from bot.slack_api import fetch_json_capped
from bot.utils.text import escape_mrkdwn
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

API_URL = "https://ws.audioscrobbler.com/2.0/"
PERIODS = ("7day", "1month", "3month", "6month", "12month", "overall")
_TOP_METHODS = {
    "artists": "user.gettopartists",
    "tracks": "user.gettoptracks",
    "albums": "user.gettopalbums",
}


def _settings():
    return runtime.settings


def configured() -> bool:
    settings = _settings()
    return bool(
        getattr(settings, "lastfm_api_key", None)
        and getattr(settings, "lastfm_user", None)
    )


def _params(method: str) -> dict[str, str]:
    return {
        "method": method,
        "user": str(getattr(_settings(), "lastfm_user", "") or ""),
        "api_key": str(getattr(_settings(), "lastfm_api_key", "") or ""),
        "format": "json",
    }


async def _get(method: str, **extra: Any) -> dict[str, Any] | None:
    if not configured():
        return None
    params = _params(method)
    params.update({key: str(value) for key, value in extra.items() if value is not None})
    try:
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            status, data = await fetch_json_capped(http, API_URL, params=params)
    except Exception as exc:  # noqa: BLE001
        # The request URL carries api_key in its query string.
        logger.warning("last.fm %s failed: %s", method, type(exc).__name__)
        return None
    if status != 200:
        logger.warning("last.fm %s failed: HTTP %s", method, status)
        return None
    if data is None:
        logger.warning("last.fm %s failed: unreadable or oversized response", method)
        return None
    return data if isinstance(data, dict) else None


def _track_line(track: dict[str, Any]) -> str:
    # names come from the Last.fm API; escape before they reach mrkdwn
    artist = escape_mrkdwn(str((track.get("artist") or {}).get("#text") or "?"))
    album = escape_mrkdwn(str((track.get("album") or {}).get("#text") or ""))
    line = f"{escape_mrkdwn(str(track.get('name') or '?'))} by {artist}"
    return f"{line} ({album})" if album else line


async def now_playing() -> str:
    if not configured():
        return "last.fm isn't configured (LASTFM_API_KEY / LASTFM_USER missing)"
    data = await _get("user.getrecenttracks", limit=5)
    if data is None:
        return "last.fm lookup failed, check my logs."
    tracks = (data.get("recenttracks") or {}).get("track") or []
    if isinstance(tracks, dict):
        tracks = [tracks]
    if not tracks:
        return "no scrobbles found on last.fm."
    first = tracks[0]
    if (first.get("@attr") or {}).get("nowplaying") == "true":
        head = f"playing right now: {_track_line(first)}"
        rest = tracks[1:]
    else:
        head = "nothing playing right now"
        rest = tracks
    recent = [
        f"- {_track_line(track)}"
        for track in rest[:4]
        if (track.get("@attr") or {}).get("nowplaying") != "true"
    ]
    return head + ("\nrecently played:\n" + "\n".join(recent) if recent else "")


async def top(kind: str = "artists", period: str = "7day", limit: int = 10) -> list[str] | None:
    if not configured() or kind not in _TOP_METHODS or period not in PERIODS:
        return None
    data = await _get(
        _TOP_METHODS[kind], period=period, limit=max(1, min(20, int(limit)))
    )
    if data is None:
        return None
    section = data.get(f"top{kind}") or {}
    items = section.get(kind[:-1]) or []
    lines = []
    for item in items:
        name = escape_mrkdwn(str(item.get("name") or "?"))
        if kind != "artists":
            name += f" by {escape_mrkdwn(str((item.get('artist') or {}).get('name') or '?'))}"
        lines.append(f"{name} ({item.get('playcount') or '?'} plays)")
    return lines


async def scrobbles_today() -> int | None:
    if not configured():
        return None
    midnight = datetime.now(tzinfo()).replace(hour=0, minute=0, second=0, microsecond=0)
    data = await _get(
        "user.getrecenttracks", limit=1, **{"from": int(midnight.timestamp())}
    )
    if data is None:
        return None
    total = ((data.get("recenttracks") or {}).get("@attr") or {}).get("total")
    try:
        return int(total)
    except (TypeError, ValueError):
        return None


__all__ = [
    "PERIODS",
    "configured",
    "now_playing",
    "scrobbles_today",
    "top",
]
