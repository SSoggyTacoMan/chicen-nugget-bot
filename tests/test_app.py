import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import app as app_module
from bot.owner_posting import OwnerPostingResult
from bot.runtime import runtime


def _settings(tmp_path):
    return SimpleNamespace(
        missing_required=list,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "bot.db",
        slack_bot_token="xoxb-token",
        slack_app_token="xapp-token",
        auto_join_channels=(),
        owner_user_id="U_OWNER",
        slack_user_token="",
        slack_web_token="",
        slack_user_cookie="",
        slack_web_cookie="",
        ai_enabled=False,
        access_enabled=False,
        recap_channel_id=None,
        welcomer_enabled=False,
        bot_name="nugget",
    )


def test_run_refuses_to_start_without_required_settings(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        SimpleNamespace(missing_required=lambda: ["SLACK_BOT_TOKEN", "OWNER_USER_ID"]),
    )
    monkeypatch.setattr(app_module, "setup_logging", lambda: None)
    with pytest.raises(SystemExit) as exc:
        asyncio.run(app_module.run())
    assert "SLACK_BOT_TOKEN" in str(exc.value)
    assert "OWNER_USER_ID" in str(exc.value)


def test_run_wires_the_app_and_shuts_down_cleanly(tmp_path, monkeypatch):
    class FakeClient:
        async def auth_test(self):
            return {"user_id": "U_BOT", "bot_id": "B1", "team_id": "T1", "team": "team"}

    class FakeApp:
        def __init__(self, token):
            assert token == "xoxb-token"
            self.client = FakeClient()

    class FakeDatabase:
        def __init__(self, path):
            self.path = path
            self.closed = False

        def init(self):
            pass

        def kv_get(self, key):
            return None

        def close(self):
            self.closed = True

    class FakeHandler:
        def __init__(self, app, token):
            self.app = app
            self.token = token
            self.started = False

        async def start_async(self):
            self.started = True

    old_runtime = {
        name: getattr(runtime, name)
        for name in (
            "db",
            "settings",
            "app",
            "client",
            "bot_user_id",
            "bot_id",
            "team_id",
            "user_id",
            "user_client",
            "owner_client",
            "owner_user_id",
            "agent",
            "budget",
            "ai_limiter",
            "ai_global_limiter",
            "gate",
            "user_gateway",
            "started_at",
        )
    }
    try:
        runtime.agent = None
        runtime.user_gateway = None
        runtime.user_client = None
        monkeypatch.setattr(app_module, "settings", _settings(tmp_path))
        monkeypatch.setattr(app_module, "setup_logging", lambda: None)
        monkeypatch.setattr(app_module, "secure_runtime_paths", lambda _settings: None)
        monkeypatch.setattr(app_module, "AsyncApp", FakeApp)
        monkeypatch.setattr(app_module, "AsyncSocketModeHandler", FakeHandler)
        monkeypatch.setattr(app_module, "Database", FakeDatabase)
        monkeypatch.setattr(app_module, "register", lambda _app: None)
        monkeypatch.setattr(
            app_module,
            "activate_owner_posting",
            AsyncMock(return_value=OwnerPostingResult()),
        )
        monkeypatch.setattr(app_module.scheduler, "start", lambda: None)
        monkeypatch.setattr(app_module.scheduler, "stop", AsyncMock())
        monkeypatch.setattr(app_module.quota_watch, "stop", AsyncMock())

        asyncio.run(app_module.run())

        assert runtime.bot_user_id == "U_BOT"
        assert runtime.bot_id == "B1"
        assert runtime.team_id == "T1"
        assert runtime.client is not None
        assert runtime.db.closed is True
        app_module.scheduler.stop.assert_awaited_once()
        app_module.quota_watch.stop.assert_awaited_once()
    finally:
        for name, value in old_runtime.items():
            setattr(runtime, name, value)
