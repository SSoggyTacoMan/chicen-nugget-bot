import asyncio
import json
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

from bot import weather
from bot.runtime import runtime


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


class _StreamResp:
    """Async-CM stand-in for httpx's streaming response."""

    def __init__(self, response):
        self._response = response
        self.status_code = response.status_code
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self):
        yield json.dumps(self._response.payload).encode()


class FakeHttp:
    responses: ClassVar[list] = []
    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.headers = kwargs.get("headers")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None):
        FakeHttp.calls.append((url, params))
        response = FakeHttp.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def stream(self, method, url, params=None, **kwargs):
        FakeHttp.calls.append((url, params))
        response = FakeHttp.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return _StreamResp(response)


def test_home_location_prefers_the_database_override(tmp_path):
    db = SimpleNamespace(kv_get=lambda key: "Berlin" if key == "config:weather_location" else None)
    old = (runtime.db, runtime.settings)
    runtime.db = db
    runtime.settings = SimpleNamespace(weather_default_location="Paris")
    try:
        assert weather.home_location() == "Berlin"
    finally:
        runtime.db, runtime.settings = old

    runtime.db = None
    runtime.settings = SimpleNamespace(weather_default_location=" Paris ")
    try:
        assert weather.home_location() == "Paris"
    finally:
        runtime.db, runtime.settings = old


def test_pick_returns_the_first_value_or_default():
    assert weather._pick([1, 2]) == 1
    assert weather._pick([]) is None
    assert weather._pick(None, "?") == "?"


def test_current_combines_geocoding_and_forecast(monkeypatch):
    FakeHttp.responses = [
        Response(
            {
                "current": {
                    "temperature_2m": 12,
                    "apparent_temperature": 10,
                    "weather_code": 2,
                    "cloud_cover": 40,
                },
                "daily": {
                    "temperature_2m_max": [15],
                    "temperature_2m_min": [8],
                    "sunset": ["2026-12-04T16:30"],
                    "precipitation_probability_max": [20],
                },
                "timezone": "Europe/Berlin",
            }
        )
    ]
    FakeHttp.calls = []
    monkeypatch.setattr(weather.httpx, "AsyncClient", FakeHttp)
    monkeypatch.setattr(
        weather,
        "_place",
        AsyncMock(
            return_value={
                "name": "Berlin",
                "country": "Germany",
                "latitude": 52.5,
                "longitude": 13.4,
            }
        ),
    )

    data = asyncio.run(weather.current("Berlin"))
    assert data["label"] == "Berlin, Germany"
    assert data["timezone"] == "Europe/Berlin"
    assert data["sunset"] == "2026-12-04T16:30"
    assert data["current"]["temperature_2m"] == 12
    assert FakeHttp.calls[0][0].endswith("/v1/forecast")
    assert FakeHttp.calls[0][1]["latitude"] == 52.5


def test_current_handles_missing_location_geocode_and_http_errors(monkeypatch):
    monkeypatch.setattr(weather, "_place", AsyncMock(return_value=None))
    assert asyncio.run(weather.current("Nowhere")) is None

    monkeypatch.setattr(
        weather,
        "_place",
        AsyncMock(return_value={"name": "X", "latitude": 1, "longitude": 2}),
    )
    FakeHttp.responses = [RuntimeError("offline")]
    monkeypatch.setattr(weather.httpx, "AsyncClient", FakeHttp)
    assert asyncio.run(weather.current("X")) is None

    assert asyncio.run(weather.current("")) is None


def test_line_formats_the_current_weather(monkeypatch):
    async def fake_current(location=None):
        return {
            "current": {
                "weather_code": 61,
                "temperature_2m": 12,
                "apparent_temperature": 10,
            },
            "daily": {
                "temperature_2m_max": [15],
                "temperature_2m_min": [8],
                "precipitation_probability_max": [75],
            },
        }

    monkeypatch.setattr(weather, "current", fake_current)
    text = asyncio.run(weather.line("Berlin"))
    assert "light rain" in text
    assert "12°C" in text
    assert "feels 10°C" in text
    assert "high 15°" in text
    assert "rain 75%" in text

    async def no_data(location=None):
        return None

    monkeypatch.setattr(weather, "current", no_data)
    assert asyncio.run(weather.line("Nowhere")) is None


def test_sunset_cloud_extracts_values_and_tolerates_bad_cloud(monkeypatch):
    async def fake_current(location=None):
        return {
            "current": {"cloud_cover": "40"},
            "daily": {"sunset": ["2026-12-04T16:30:12"]},
        }

    monkeypatch.setattr(weather, "current", fake_current)
    assert asyncio.run(weather.sunset_cloud()) == ("30:12", 40)

    async def bad_cloud(location=None):
        return {"current": {"cloud_cover": "lots"}, "daily": {"sunset": []}}

    monkeypatch.setattr(weather, "current", bad_cloud)
    assert asyncio.run(weather.sunset_cloud()) == (None, None)

    async def no_data(location=None):
        return None

    monkeypatch.setattr(weather, "current", no_data)
    assert asyncio.run(weather.sunset_cloud()) == (None, None)
