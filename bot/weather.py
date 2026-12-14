"""Small open-meteo helper shared by the morning DM and the sky check."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from bot.runtime import runtime
from bot.slack_api import fetch_json_capped

logger = logging.getLogger(__name__)

WEATHER_CODES = {
    0: "clear",
    1: "mostly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    80: "rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    95: "thunderstorm",
}


def home_location() -> str:
    db = runtime.db
    override = db.kv_get("config:weather_location") if db else None
    return str(override or getattr(runtime.settings, "weather_default_location", "") or "").strip()


async def _place(location: str) -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            status, payload = await fetch_json_capped(
                http,
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": location, "count": 1, "language": "en", "format": "json"},
            )
            if status != 200 or not isinstance(payload, dict):
                logger.warning("weather geocode http %s", status)
                return None
            results = payload.get("results") or []
    except Exception:  # noqa: BLE001
        logger.warning("weather geocode failed", exc_info=True)
        return None
    return results[0] if results else None


async def current(location: str | None = None) -> dict[str, Any] | None:
    location = (location or home_location()).strip()
    if not location:
        return None
    place = await _place(location)
    if not place:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            status, data = await fetch_json_capped(
                http,
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,apparent_temperature,weather_code,cloud_cover",
                    "daily": "temperature_2m_max,temperature_2m_min,sunset,precipitation_probability_max",
                    "timezone": "auto",
                    "forecast_days": 1,
                },
            )
            if status != 200 or not isinstance(data, dict):
                logger.warning("weather forecast http %s", status)
                return None
    except Exception:  # noqa: BLE001
        logger.warning("weather forecast failed", exc_info=True)
        return None
    label = ", ".join(
        str(part) for part in (place.get("name"), place.get("country")) if part
    )
    return {
        "label": label or location,
        "current": data.get("current") or {},
        "daily": data.get("daily") or {},
        "timezone": data.get("timezone") or "local",
        "latitude": place.get("latitude"),
        "longitude": place.get("longitude"),
        "sunset": _pick((data.get("daily") or {}).get("sunset")),
    }


def _pick(values: list[Any] | None, default: Any = None) -> Any:
    return values[0] if values else default


async def line(location: str | None = None) -> str | None:
    data = await current(location)
    if not data:
        return None
    current_data = data["current"]
    daily = data["daily"]
    code = current_data.get("weather_code")
    return (
        f"{WEATHER_CODES.get(code, 'unknown')} · {current_data.get('temperature_2m')}°C "
        f"(feels {current_data.get('apparent_temperature')}°C) · "
        f"high {_pick(daily.get('temperature_2m_max'), '?')}° / "
        f"low {_pick(daily.get('temperature_2m_min'), '?')}° · "
        f"rain {_pick(daily.get('precipitation_probability_max'), '?')}%"
    )


async def sunset_cloud(location: str | None = None) -> tuple[str | None, int | None]:
    data = await current(location)
    if not data:
        return None, None
    sunset = _pick(data["daily"].get("sunset"))
    cloud = data["current"].get("cloud_cover")
    try:
        cloud_value = int(cloud) if cloud is not None else None
    except (TypeError, ValueError):
        cloud_value = None
    return (str(sunset)[-5:] if sunset else None), cloud_value


__all__ = ["WEATHER_CODES", "current", "home_location", "line", "sunset_cloud"]
