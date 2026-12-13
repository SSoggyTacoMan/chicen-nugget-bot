import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import watchers
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "watchers.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "owner_user_id": "U_OWNER",
        "github_watch": False,
        "github_watch_interval": 300,
        "watch_github_notifications": False,
        "watch_github_notifications_interval": 600,
        "watch_email": False,
        "watch_email_interval": 900,
        "watch_email_limit": 5,
        "watch_urls": (),
        "watch_url_interval": 300,
        "watch_url_timeout": 10,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_kv_helpers_parse_bools_ints_and_csv(tmp_path):
    db = _db(tmp_path)
    assert watchers._kv_bool(None, "x", True) is True
    assert watchers._kv_bool(db, "x", True) is True
    db.kv_set("config:x", "yes")
    assert watchers._kv_bool(db, "x", False) is True
    db.kv_set("config:x", "off")
    assert watchers._kv_bool(db, "x", True) is False

    assert watchers._kv_int(db, "n", 5) == 5
    db.kv_set("config:n", "12")
    assert watchers._kv_int(db, "n", 5) == 12
    db.kv_set("config:n", "bad")
    assert watchers._kv_int(db, "n", 5) == 5

    assert watchers._kv_csv(db, "list", ("a",)) == ("a",)
    db.kv_set("config:list", " a, ,b ")
    assert watchers._kv_csv(db, "list", ()) == ("a", "b")


def test_watcher_config_reads_overrides_and_clamps_values(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        config = watchers.watcher_config()
        assert config["github_ci"] is False
        assert config["github_ci_interval"] == 300
        assert config["email_limit"] == 5

        db.kv_set("config:watch_github_ci", "true")
        db.kv_set("config:watch_github_ci_interval", "5")
        db.kv_set("config:watch_email_limit", "99")
        db.kv_set("config:watch_urls", "https://a.example,https://b.example")
        db.kv_set("config:watch_url_timeout", "1")
        config = watchers.watcher_config()
        assert config["github_ci"] is True
        assert config["github_ci_interval"] == 60
        assert config["email_limit"] == 10
        assert config["urls"] == ("https://a.example", "https://b.example")
        assert config["url_timeout"] == 5

        # the URL list is capped so one config value can't become a request storm
        many = ",".join(f"https://u{i}.example" for i in range(100))
        db.kv_set("config:watch_urls", many + "," + "x" * 3000)
        config = watchers.watcher_config()
        assert len(config["urls"]) == 25
        assert all(len(url) <= 2000 for url in config["urls"])
    finally:
        runtime.db, runtime.settings = old


def test_seen_state_roundtrip_and_corruption(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        assert watchers._seen("missing") is None
        db.kv_set("watch:test", "not json")
        assert watchers._seen("watch:test") == set()
        db.kv_set("watch:test", json.dumps(["a", "b"]))
        assert watchers._seen("watch:test") == {"a", "b"}
        db.kv_set("watch:test", json.dumps({"a": 1}))
        assert watchers._seen("watch:test") == set()

        watchers._save_seen("watch:test", ["c"], {"a"})
        assert watchers._seen("watch:test") == {"a", "c"}
        assert watchers._seen("watch:missing") is None
    finally:
        runtime.db = old

    runtime.db = None
    try:
        assert watchers._seen("x") is None
        watchers._save_seen("x", ["a"], set())
    finally:
        runtime.db = db


def test_github_repo_normalizes_and_validates(monkeypatch, tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        monkeypatch.setattr(
            watchers.integrations,
            "github_config",
            lambda *_args: {"token": "t", "repo": "https://github.com/org/repo.git"},
        )
        assert watchers._github_repo() == ("t", "org/repo")

        monkeypatch.setattr(
            watchers.integrations,
            "github_config",
            lambda *_args: {"token": "t", "repo": "not a repo"},
        )
        assert watchers._github_repo() == ("t", "")

        runtime.db = None
        assert watchers._github_repo() == ("", "")
    finally:
        runtime.db, runtime.settings = old


def test_github_ci_baselines_then_reports_failures(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_github_ci", "true")
        monkeypatch.setattr(watchers, "_last_ci", -1e9)
        monkeypatch.setattr(watchers, "_github_repo", lambda: ("token", "org/repo"))
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        class Response:
            status_code = 200

            def json(self):
                return {
                    "workflow_runs": [
                        {"id": 1, "conclusion": "failure", "name": "CI"},
                        {"id": 2, "conclusion": "success", "name": "CI"},
                    ]
                }

        class FakeHttp:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                return Response()

        monkeypatch.setattr(watchers.httpx, "AsyncClient", FakeHttp)
        asyncio.run(watchers._github_ci())
        assert notify.await_count == 0
        assert watchers._seen(watchers.CI_SEEN_KEY) == {"1", "2"}

        monkeypatch.setattr(watchers, "_last_ci", -1e9)

        class FailureResponse(Response):
            def json(self):
                return {
                    "workflow_runs": [
                        {"id": 3, "conclusion": "failure", "name": "CI", "head_branch": "main", "html_url": "https://x"},
                    ]
                }

        class FailureHttp(FakeHttp):
            async def get(self, url, headers=None):
                return FailureResponse()

        monkeypatch.setattr(watchers.httpx, "AsyncClient", FailureHttp)
        asyncio.run(watchers._github_ci())
        assert notify.await_count == 1
        assert "CI failed" in notify.await_args.args[0]
        assert "3" in watchers._seen(watchers.CI_SEEN_KEY)
    finally:
        runtime.db, runtime.settings = old


def test_github_ci_skips_disabled_missing_repo_and_errors(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        monkeypatch.setattr(watchers, "_last_ci", -1e9)
        asyncio.run(watchers._github_ci())

        db.kv_set("config:watch_github_ci", "true")
        monkeypatch.setattr(watchers, "_github_repo", lambda: ("", ""))
        asyncio.run(watchers._github_ci())

        monkeypatch.setattr(watchers, "_github_repo", lambda: ("token", "org/repo"))
        monkeypatch.setattr(watchers, "_last_ci", -1e9)

        class BrokenHttp:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                raise RuntimeError("offline")

        monkeypatch.setattr(watchers.httpx, "AsyncClient", BrokenHttp)
        asyncio.run(watchers._github_ci())
    finally:
        runtime.db, runtime.settings = old


def test_notify_requires_owner_quiet_and_proactive_permission(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings, runtime.client)
    runtime.db, runtime.settings = db, _settings()
    runtime.client = SimpleNamespace()
    try:
        post = AsyncMock(return_value={"ok": True})
        monkeypatch.setattr(watchers, "post", post)
        monkeypatch.setattr(watchers, "is_quiet_now", lambda _settings: False)
        monkeypatch.setattr(watchers, "proactive_available", lambda *_args: True)
        note = MagicMock()
        monkeypatch.setattr(watchers, "note_proactive", note)

        assert asyncio.run(watchers._notify("hello")) is True
        post.assert_awaited_once()
        note.assert_called_once()

        post.reset_mock()
        monkeypatch.setattr(watchers, "is_quiet_now", lambda _settings: True)
        assert asyncio.run(watchers._notify("hello")) is False
        assert post.await_count == 0

        monkeypatch.setattr(watchers, "is_quiet_now", lambda _settings: False)
        monkeypatch.setattr(watchers, "proactive_available", lambda *_args: False)
        assert asyncio.run(watchers._notify("hello")) is False

        runtime.db = None
        assert asyncio.run(watchers._notify("hello")) is False
    finally:
        runtime.db, runtime.settings, runtime.client = old


def test_url_up_checks_the_status_code_without_reading_the_body(monkeypatch):
    class StreamResp:
        def __init__(self, status_code):
            self.status_code = status_code

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeHttp:
        status_code = 204

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            return StreamResp(self.status_code)

        def get(self, url):
            raise AssertionError("status check must not download the body")

    monkeypatch.setattr(watchers.httpx, "AsyncClient", FakeHttp)
    assert asyncio.run(watchers._url_up("https://example.com", 5)) is True

    class BadHttp(FakeHttp):
        status_code = 500

    monkeypatch.setattr(watchers.httpx, "AsyncClient", BadHttp)
    assert asyncio.run(watchers._url_up("https://example.com", 5)) is False

    class BrokenHttp(FakeHttp):
        def stream(self, method, url):
            raise RuntimeError("offline")

    monkeypatch.setattr(watchers.httpx, "AsyncClient", BrokenHttp)
    assert asyncio.run(watchers._url_up("https://example.com", 5)) is False


def test_tick_calls_every_watcher(monkeypatch):
    calls = []
    for name in ("_github_ci", "_github_notifications", "_email", "_urls"):
        async def fake(*args, _name=name):
            calls.append(_name)

        monkeypatch.setattr(watchers, name, fake)
    asyncio.run(watchers.tick())
    assert calls == ["_github_ci", "_github_notifications", "_email", "_urls"]
