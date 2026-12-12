import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import hackatime_watch, morning, sky
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "optional.db"))
    db.init()
    return db


def _settings(**overrides):
    values = {
        "owner_user_id": "U_OWNER",
        "github_username": "",
        "ai_enabled": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class Response:
    def __init__(self, status=200, payload=None, body: bytes | None = None):
        self.status_code = status
        self.payload = payload
        self._body = body if body is not None else (
            json.dumps(payload).encode() if payload is not None else b""
        )
        self.headers = {"content-length": str(len(self._body))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload

    async def aiter_bytes(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeHttp:
    responses: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        response = FakeHttp.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def stream(self, method, url, **kwargs):
        response = FakeHttp.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_hackatime_enabled_flag():
    db = SimpleNamespace(kv_get=lambda key: None)
    assert hackatime_watch._enabled(db) is False
    for value in ("1", "true", "ON", "yes"):
        db = SimpleNamespace(kv_get=lambda key, value=value: value)
        assert hackatime_watch._enabled(db) is True


def test_hackatime_total_seconds_reads_the_username_and_api(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        assert asyncio.run(hackatime_watch.total_seconds()) is None

        db.kv_set("config:github_username", "bob")
        FakeHttp.responses = [Response(payload={"data": {"total_seconds": "7200"}})]
        monkeypatch.setattr(hackatime_watch.httpx, "AsyncClient", FakeHttp)
        assert asyncio.run(hackatime_watch.total_seconds()) == 7200

        FakeHttp.responses = [Response(status=500)]
        assert asyncio.run(hackatime_watch.total_seconds()) is None

        FakeHttp.responses = [RuntimeError("offline")]
        assert asyncio.run(hackatime_watch.total_seconds()) is None

        FakeHttp.responses = [Response(payload={"data": {"total_seconds": "bad"}})]
        assert asyncio.run(hackatime_watch.total_seconds()) is None

        # an oversized body is refused before it is parsed
        FakeHttp.responses = [
            Response(body=b"x" * (hackatime_watch.MAX_RESPONSE_BYTES + 1))
        ]
        assert asyncio.run(hackatime_watch.total_seconds()) is None
    finally:
        runtime.db, runtime.settings = old


def test_hackatime_check_baselines_and_reports_new_hours(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        monkeypatch.setattr(hackatime_watch, "total_seconds", AsyncMock(return_value=None))
        assert asyncio.run(hackatime_watch.check()) is None

        monkeypatch.setattr(
            hackatime_watch, "total_seconds", AsyncMock(return_value=3600 * 10 + 5)
        )
        assert asyncio.run(hackatime_watch.check()) is None
        assert db.kv_get(hackatime_watch.SEEN_KEY) == "10"

        assert asyncio.run(hackatime_watch.check()) is None
        monkeypatch.setattr(
            hackatime_watch, "total_seconds", AsyncMock(return_value=3600 * 11)
        )
        assert asyncio.run(hackatime_watch.check()) == 11
        assert db.kv_get(hackatime_watch.SEEN_KEY) == "11"

        db.kv_set(hackatime_watch.SEEN_KEY, "not-a-number")
        assert asyncio.run(hackatime_watch.check()) == 11
    finally:
        runtime.db = old


def test_hackatime_tick_respects_enabled_and_interval(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client, runtime.user_client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    runtime.user_client = None
    try:
        monkeypatch.setattr(hackatime_watch, "_last_check", -1e9)
        asyncio.run(hackatime_watch.tick())
        assert hackatime_watch._last_check == -1e9

        db.kv_set("config:hackatime_watch", "true")
        db.kv_set("config:hackatime_interval", "300")
        check = AsyncMock(return_value=None)
        monkeypatch.setattr(hackatime_watch, "check", check)
        asyncio.run(hackatime_watch.tick())
        assert check.await_count == 1
        assert hackatime_watch._last_check > 0

        asyncio.run(hackatime_watch.tick())
        assert check.await_count == 1

        monkeypatch.setattr(hackatime_watch, "_last_check", -1e9)
        check.return_value = 12
        post = AsyncMock()
        monkeypatch.setattr(hackatime_watch, "post", post)
        asyncio.run(hackatime_watch.tick())
        assert post.await_count == 1
        assert "12h" in post.await_args.args[2]

        runtime.settings = _settings(owner_user_id="")
        monkeypatch.setattr(hackatime_watch, "_last_check", -1e9)
        post.reset_mock()
        asyncio.run(hackatime_watch.tick())
        assert post.await_count == 0
    finally:
        runtime.db, runtime.settings, runtime.client, runtime.user_client = old


def test_hackatime_command_is_owner_only_and_reports_totals(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(hackatime_watch, "post_ephemeral", ephemeral)
        asyncio.run(
            hackatime_watch.cmd_hackatime(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        monkeypatch.setattr(hackatime_watch, "total_seconds", AsyncMock(return_value=None))
        asyncio.run(
            hackatime_watch.cmd_hackatime(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "couldn't read Hackatime" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            hackatime_watch, "total_seconds", AsyncMock(return_value=3600 * 9 + 5)
        )
        asyncio.run(
            hackatime_watch.cmd_hackatime(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "9h" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_morning_news_line_reads_the_top_story(monkeypatch):
    FakeHttp.responses = [
        Response(payload=[123]),
        Response(payload={"title": "A headline"}),
    ]
    monkeypatch.setattr(morning.httpx, "AsyncClient", FakeHttp)
    assert asyncio.run(morning._news_line()) == "A headline"

    FakeHttp.responses = [Response(payload=[])]
    assert asyncio.run(morning._news_line()) is None

    FakeHttp.responses = [RuntimeError("offline")]
    assert asyncio.run(morning._news_line()) is None

    FakeHttp.responses = [Response(payload=[1]), Response(payload={"title": " "})]
    assert asyncio.run(morning._news_line()) is None


def test_morning_holiday_country_override_and_validation(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        assert morning._holiday_country() == "US"
        db.kv_set("config:holiday_country", "gb")
        assert morning._holiday_country() == "GB"
        db.kv_set("config:holiday_country", "nope")
        assert morning._holiday_country() == "US"
    finally:
        runtime.db = old

    runtime.db = None
    try:
        assert morning._holiday_country() == "US"
    finally:
        runtime.db = db


def test_morning_command_is_owner_only(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr("bot.slack_api.post_ephemeral", ephemeral)
        asyncio.run(
            morning.cmd_morning(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        monkeypatch.setattr(morning, "build_morning", AsyncMock(return_value="morning!"))
        asyncio.run(
            morning.cmd_morning(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert ephemeral.await_args.args[3] == "morning!"

        monkeypatch.setattr(morning, "build_morning", AsyncMock(return_value=None))
        asyncio.run(
            morning.cmd_morning(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "nothing for the morning" in ephemeral.await_args.args[3]
    finally:
        runtime.settings = old


def test_sky_kp_reads_the_latest_valid_row(monkeypatch):
    FakeHttp.responses = [
        Response(
            payload=[
                {"kp_index": "bad"},
                {"estimated_kp": 5.5},
                {"kp": 7},
            ]
        )
    ]
    monkeypatch.setattr(sky.httpx, "AsyncClient", FakeHttp)
    assert asyncio.run(sky._kp()) == 7.0

    FakeHttp.responses = [Response(payload={"not": "a list"})]
    assert asyncio.run(sky._kp()) is None

    FakeHttp.responses = [RuntimeError("offline")]
    assert asyncio.run(sky._kp()) is None

    FakeHttp.responses = [Response(payload=[{"other": 1}])]
    assert asyncio.run(sky._kp()) is None


def test_sky_meteor_today_matches_the_calendar(monkeypatch):
    now = datetime.now()
    monkeypatch.setattr(sky, "METEOR_SHOWERS", [(now.month, now.day, "test-shower")])
    assert sky._meteor_today() == "test-shower"

    monkeypatch.setattr(sky, "METEOR_SHOWERS", [])
    assert sky._meteor_today() is None


def test_sky_planetary_facts_requires_config_and_data(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        assert asyncio.run(sky._planetary_facts()) == []
        db.kv_set("config:sky_planets", "true")
        monkeypatch.setattr(
            sky.weather, "current", AsyncMock(return_value=None)
        )
        assert asyncio.run(sky._planetary_facts()) == []

        monkeypatch.setattr(
            sky.weather,
            "current",
            AsyncMock(
                return_value={
                    "sunset": "not-a-date",
                    "latitude": 1,
                    "longitude": 2,
                }
            ),
        )
        assert asyncio.run(sky._planetary_facts()) == []
    finally:
        runtime.db = old


def test_sky_command_is_owner_only(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr("bot.slack_api.post_ephemeral", ephemeral)
        asyncio.run(
            sky.cmd_sky(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        monkeypatch.setattr(sky, "build_sky", AsyncMock(return_value="look up"))
        asyncio.run(
            sky.cmd_sky(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert ephemeral.await_args.args[3] == "look up"

        monkeypatch.setattr(sky, "build_sky", AsyncMock(return_value=None))
        asyncio.run(
            sky.cmd_sky(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "nothing special" in ephemeral.await_args.args[3]
    finally:
        runtime.settings = old
