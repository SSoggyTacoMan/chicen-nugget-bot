import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.features import wrapup
from bot.runtime import runtime


def _settings(**overrides):
    values = {
        "owner_user_id": "U_OWNER",
        "ai_enabled": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_github_commits_today_returns_none_without_a_username(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = SimpleNamespace(), _settings()
    try:
        monkeypatch.setattr(
            wrapup.integrations, "github_config", lambda *_args: {"username": ""}
        )
        assert asyncio.run(wrapup.github_commits_today()) is None
    finally:
        runtime.db, runtime.settings = old


def test_github_commits_today_counts_commits_and_repositories(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = SimpleNamespace(), _settings()
    try:
        monkeypatch.setattr(
            wrapup.integrations,
            "github_config",
            lambda *_args: {"username": "alice", "token": "token"},
        )

        class Response:
            status_code = 200

            def json(self):
                return {
                    "total_count": 4,
                    "items": [
                        {"repository": {"full_name": "org/repo"}},
                        {"repository": {"full_name": "org/other"}},
                        {"repository": {"full_name": "org/repo"}},
                        {"repository": {}},
                    ],
                }

        class FakeHttp:
            def __init__(self, *args, **kwargs):
                self.headers = kwargs.get("headers")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params=None):
                assert params["q"].startswith("author:alice")
                return Response()

        monkeypatch.setattr(wrapup.httpx, "AsyncClient", FakeHttp)
        total, repos = asyncio.run(wrapup.github_commits_today())
        assert total == 4
        assert repos == ["org/other", "org/repo"]
    finally:
        runtime.db, runtime.settings = old


def test_github_commits_today_handles_http_and_network_errors(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = SimpleNamespace(), _settings()
    try:
        monkeypatch.setattr(
            wrapup.integrations,
            "github_config",
            lambda *_args: {"username": "alice"},
        )

        class Response:
            status_code = 500

            def json(self):
                return {}

        class FakeHttp:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params=None):
                return Response()

        monkeypatch.setattr(wrapup.httpx, "AsyncClient", FakeHttp)
        assert asyncio.run(wrapup.github_commits_today()) is None

        class BrokenHttp(FakeHttp):
            async def get(self, url, params=None):
                raise RuntimeError("offline")

        monkeypatch.setattr(wrapup.httpx, "AsyncClient", BrokenHttp)
        assert asyncio.run(wrapup.github_commits_today()) is None
    finally:
        runtime.db, runtime.settings = old


def test_facts_collect_available_numbers(monkeypatch):
    db = SimpleNamespace(list_tasks=lambda owner: [{"id": 1}, {"id": 2}])
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        monkeypatch.setattr(
            wrapup.message_stats, "messages_sent_cached", AsyncMock(return_value=42)
        )
        monkeypatch.setattr(
            wrapup.message_stats, "average_per_day", AsyncMock(return_value=(10.4, 14))
        )
        monkeypatch.setattr(
            wrapup,
            "github_commits_today",
            AsyncMock(return_value=(3, ["org/repo"])),
        )
        monkeypatch.setattr(wrapup.lastfm, "scrobbles_today", AsyncMock(return_value=7))

        facts = asyncio.run(wrapup._facts())
        assert "slack messages today: 42" in facts
        assert "his usual average is about 10 slack messages a day" in facts
        assert "github commits today: 3 (in org/repo)" in facts
        assert "open tasks: 2" in facts
        assert "tracks played today: 7" in facts
    finally:
        runtime.db, runtime.settings = old


def test_facts_skip_unavailable_sources(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = None, _settings()
    try:
        monkeypatch.setattr(
            wrapup.message_stats, "messages_sent_cached", AsyncMock(return_value=-1)
        )
        monkeypatch.setattr(
            wrapup, "github_commits_today", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(wrapup.lastfm, "scrobbles_today", AsyncMock(return_value=None))
        assert asyncio.run(wrapup._facts()) == []
    finally:
        runtime.db, runtime.settings = old


def test_cmd_wrapup_is_owner_only_and_posts_the_result(monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = SimpleNamespace(), _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr("bot.slack_api.post_ephemeral", ephemeral)

        asyncio.run(
            wrapup.cmd_wrapup(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            wrapup, "build_wrapup", AsyncMock(return_value="warm summary")
        )
        asyncio.run(
            wrapup.cmd_wrapup(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert ephemeral.await_args.args[3] == "warm summary"

        monkeypatch.setattr(wrapup, "build_wrapup", AsyncMock(return_value=None))
        asyncio.run(
            wrapup.cmd_wrapup(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "nothing to wrap up" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old
