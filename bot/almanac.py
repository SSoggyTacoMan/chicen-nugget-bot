"""Wikipedia's on-this-day feed, used by the morning DM and a small tool."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from bot.slack_api import fetch_json_capped

from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

ONTHISDAY = "https://en.wikipedia.org/api/rest_v1/feed/onthisday"
HEADERS = {"User-Agent": "chicen-nugget-bot/1.0"}


async def _get(path: str) -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=10, headers=HEADERS) as http:
            status, data = await fetch_json_capped(http, ONTHISDAY + path)
            if status != 200 or not isinstance(data, dict):
                logger.warning("on-this-day fetch failed: HTTP %s %s", status, path)
                return None
    except Exception:  # noqa: BLE001
        logger.warning("on-this-day fetch failed: %s", path, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def _today() -> tuple[int, int]:
    now = datetime.now(tzinfo())
    return now.month, now.day


async def fun_days_today() -> list[str]:
    """Quirky/named days today, with religious feast days filtered out."""
    month, day = _today()
    data = await _get(f"/holidays/{month}/{day}")
    if not data:
        return []
    names = []
    for entry in data.get("holidays") or []:
        text = str(entry.get("text") or "").strip()
        if not text or text.lower().startswith("christian feast day"):
            continue
        names.append(text.splitlines()[-1].strip())
    return names


async def public_holidays_today(country: str = "US") -> list[str]:
    country = (country or "US").upper()
    if len(country) != 2 or not country.isalpha():
        country = "US"
    now = datetime.now(tzinfo())
    try:
        async with httpx.AsyncClient(timeout=10, headers=HEADERS) as http:
            status, data = await fetch_json_capped(
                http, f"https://date.nager.at/api/v3/PublicHolidays/{now.year}/{country}"
            )
            if status != 200 or not isinstance(data, list):
                logger.warning("public holiday fetch failed: HTTP %s", status)
                return []
    except Exception:  # noqa: BLE001
        logger.warning("public holiday fetch failed", exc_info=True)
        return []
    today = now.date().isoformat()
    return [
        str(item.get("localName") or item.get("name") or "")
        for item in data or []
        if str(item.get("date") or "") == today
    ]


async def on_this_day(month: int | None = None, day: int | None = None) -> list[dict[str, str]]:
    if month is None or day is None:
        month, day = _today()
    data = await _get(f"/selected/{month}/{day}")
    if not data:
        return []
    events = []
    for item in data.get("selected") or []:
        year = str(item.get("year") or "")
        text = str(item.get("text") or "").strip()
        if text:
            events.append({"year": year, "text": text})
    return events[:8]


__all__ = ["fun_days_today", "on_this_day", "public_holidays_today"]
