import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from bot import integrations
from bot.db import Database
from bot.google_oauth import (
    GoogleOAuthError,
    build_auth_url,
    normalize_token_response,
    parse_oauth_input,
)


def test_google_auth_url_contains_required_params():
    url = build_auth_url("client-123", "http://localhost:9876/oauth2callback", "state-abc")
    assert "client_id=client-123" in url
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert "state=state-abc" in url
    assert "calendar" in url
    assert "gmail.modify" in url


def test_parse_oauth_input_accepts_url_or_code():
    raw = "http://localhost:9876/oauth2callback?state=abc&code=4/xyz-123"
    assert parse_oauth_input(raw) == ("4/xyz-123", "abc")
    assert parse_oauth_input("<http://localhost:9876/oauth2callback?code=4/one>") == (
        "4/one",
        "",
    )
    assert parse_oauth_input("  4/raw-code  ") == ("4/raw-code", "")
    assert parse_oauth_input("") == ("", "")


def test_normalize_token_response():
    data = normalize_token_response(
        {"access_token": "at", "refresh_token": "rt", "expires_in": "120"}
    )
    assert data["access_token"] == "at"
    assert data["refresh_token"] == "rt"
    assert data["expires_in"] == 120
    try:
        normalize_token_response({})
    except GoogleOAuthError as exc:
        assert "access token" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("missing access token should fail")


def test_exchange_code_uses_token_endpoint():
    from bot import google_oauth

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data):
            assert url == google_oauth.GOOGLE_TOKEN_URL
            assert data["grant_type"] == "authorization_code"
            assert data["code"] == "4/code"
            return FakeResponse()

    async def run():
        with patch("bot.google_oauth.httpx.AsyncClient", FakeClient):
            tokens = await google_oauth.exchange_code(
                client_id="id",
                client_secret="secret",
                code="4/code",
                redirect_uri="http://localhost:9876/oauth2callback",
            )
        assert tokens["access_token"] == "at"

    asyncio.run(run())


def test_integrations_prefer_db_and_fall_back_to_env(tmp_path):
    db = Database(tmp_path / "integrations.db")
    db.init()
    settings = SimpleNamespace(
        google_client_id="env-client",
        google_client_secret="env-secret",
        google_refresh_token=None,
        google_access_token=None,
        google_redirect_uri="http://localhost:9876/oauth2callback",
        mac_bridge_url=None,
        mac_bridge_token=None,
        github_username="env-user",
        github_token=None,
        repo_url="https://github.com/env/repo",
        imap_host=None,
        imap_port=993,
        imap_user=None,
        imap_password=None,
        slack_owner_token=None,
        slack_owner_cookie=None,
    )

    google = integrations.google_credentials(db, settings)
    assert google["client_id"] == "env-client"

    db.kv_set("config:google_client_id", "db-client")
    google = integrations.google_credentials(db, settings)
    assert google["client_id"] == "db-client"
    assert google["client_secret"] == "env-secret"

    assert integrations.imap_config(db, settings)["port"] == "993"
    assert integrations.github_config(db, settings)["username"] == "env-user"

    db.kv_set("config:imap_host", "imap.example.com")
    db.kv_set("config:imap_user", "me@example.com")
    db.kv_set("config:imap_password", "app-password")
    assert integrations.imap_config(db, settings)["host"] == "imap.example.com"

    cleared = integrations.clear_integration(db, "email")
    assert cleared == 3
    assert integrations.imap_config(db, settings)["host"] == ""


def test_setup_modals_do_not_prefill_secrets():
    from bot.features import setup

    slack_modal = setup._integration_modal("slack")
    assert slack_modal is not None
    block_ids = {block.get("block_id") for block in slack_modal["blocks"]}
    assert {"token", "cookie"} <= block_ids
    for block in slack_modal["blocks"]:
        element = block.get("element") or {}
        if block.get("block_id") in {"token", "cookie"}:
            assert "initial_value" not in element

    google_modal = setup._google_credentials_modal()
    assert google_modal["callback_id"] == "setup_google_credentials"
    assert "http://localhost:9876/oauth2callback" in json.dumps(google_modal)

    fallback_modal = setup._config_modal("fallback")
    assert fallback_modal is not None
    for block in fallback_modal["blocks"]:
        if block.get("block_id") == "ai_router_api_key":
            assert "initial_value" not in (block.get("element") or {})


def test_setup_merge_semantics():
    from bot.features.setup import _merge

    assert _merge("", "current") == "current"
    assert _merge("new", "current") == "new"
    assert _merge("-", "current") == ""
    assert _merge("clear", "current") == ""


def test_owner_token_validation_rejects_wrong_identity():
    from bot.owner_posting import validate_owner_token

    class FakeClient:
        def __init__(self, token=None, headers=None):
            self.token = token
            self.headers = headers

        async def auth_test(self):
            if self.token == "xoxp-wrong":
                return {"user_id": "U_OTHER", "user": "other"}
            return {"user_id": "U_OWNER", "user": "owner"}

    settings = SimpleNamespace(owner_user_id="U_OWNER")

    async def run():
        with patch("bot.owner_posting.AsyncWebClient", FakeClient):
            wrong = await validate_owner_token(
                token="xoxp-wrong", cookie="", settings=settings
            )
            right = await validate_owner_token(
                token="xoxp-right", cookie="", settings=settings
            )
            bot_token = await validate_owner_token(
                token="xoxb-nope", cookie="", settings=settings
            )
            xoxc_without_cookie = await validate_owner_token(
                token="xoxc-nope", cookie="", settings=settings
            )
        assert "not the configured owner" in wrong.error
        assert right.client is not None
        assert right.user_id == "U_OWNER"
        assert "bot token" in bot_token.error
        assert "cookie" in xoxc_without_cookie.error

    asyncio.run(run())


def test_daily_briefing_collects_tasks_and_reminders(tmp_path):
    from bot.ai.tools import Toolbox, ToolContext

    db = Database(tmp_path / "briefing.db")
    db.init()
    db.add_task("U_OWNER", "ship the setup flow")
    db.add_reminder(
        "U_OWNER",
        "U_OWNER",
        "standup",
        datetime.now(UTC),
        None,
    )

    settings = MagicMock()
    box = Toolbox(settings)
    ctx = ToolContext(
        db=db,
        settings=settings,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
    )

    result = asyncio.run(
        box.execute("daily_briefing", {"include": ["tasks", "reminders"]}, ctx)
    )
    data = json.loads(result)
    assert data["sections"]["tasks"][0]["title"] == "ship the setup flow"
    assert data["sections"]["reminders"][0]["text"] == "standup"


def test_gmail_archive_uses_modify_endpoint():
    from bot.ai.tools import Toolbox, ToolContext

    settings = MagicMock()
    settings.google_access_token = "token"
    settings.google_refresh_token = None
    settings.google_client_id = None
    settings.google_client_secret = None
    box = Toolbox(settings)
    ctx = ToolContext(
        db=MagicMock(),
        settings=settings,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
        approval_token="test",
    )

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {}

    async def fake_post(self, url, *args, **kwargs):
        assert "/messages/abc123/modify" in url
        assert kwargs["json"] == {"removeLabelIds": ["INBOX"]}
        return FakeResponse()

    async def run():
        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = await box.execute(
                "gmail", {"action": "archive", "message_id": "abc123"}, ctx
            )
        assert "archived" in result

    asyncio.run(run())


def test_calendar_freebusy_returns_busy_blocks():
    from bot.ai.tools import Toolbox, ToolContext

    settings = MagicMock()
    settings.google_access_token = "token"
    settings.google_refresh_token = None
    settings.google_client_id = None
    settings.google_client_secret = None
    box = Toolbox(settings)
    ctx = ToolContext(
        db=MagicMock(),
        settings=settings,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
    )

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "calendars": {
                    "primary": {
                        "busy": [{"start": "2026-11-12T10:00:00Z", "end": "2026-11-12T11:00:00Z"}]
                    }
                }
            }

    async def fake_post(self, url, *args, **kwargs):
        assert url.endswith("/freeBusy")
        return FakeResponse()

    async def run():
        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = await box.execute("google_calendar", {"action": "freebusy"}, ctx)
        assert "2026-11-12T10:00:00Z" in result

    asyncio.run(run())


def test_setup_route_and_prompt():
    from bot.ai.agent import OPS_PATH, PROMPT_PATH
    from bot.features import router

    handler, rest = router.resolve("setup status")
    assert handler is router.cmd_setup
    assert rest == "status"

    text = PROMPT_PATH.read_text(encoding="utf-8") + "\n"
    text += OPS_PATH.read_text(encoding="utf-8")
    text = text.lower()
    assert "setup from chat" in text
    assert "integration_setup" in text
    assert "daily_briefing" in text


def _google_setup_runtime(tmp_path, monkeypatch, state: str = "state-1"):
    from bot.features import setup
    from bot.runtime import runtime

    db = Database(tmp_path / "google-setup.db")
    db.init()
    db.kv_set("config:google_client_id", "client-id")
    db.kv_set("config:google_client_secret", "client-secret")
    db.kv_set("config:google_oauth_state", state)
    settings = SimpleNamespace(
        google_client_id=None,
        google_client_secret=None,
        google_refresh_token=None,
        google_access_token=None,
        google_redirect_uri="http://localhost:9876/oauth2callback",
    )
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", settings)
    return setup, db


def test_google_code_exchange_saves_tokens(tmp_path, monkeypatch):
    setup, db = _google_setup_runtime(tmp_path, monkeypatch)

    async def fake_exchange(**kwargs):
        assert kwargs["code"] == "4/abc"
        assert kwargs["redirect_uri"] == "http://localhost:9876/oauth2callback"
        return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}

    async def fake_identity(token):
        assert token == "at"
        return {"email": "me@example.com", "calendar_ok": True}

    monkeypatch.setattr(setup, "exchange_code", fake_exchange)
    monkeypatch.setattr(setup, "fetch_identity", fake_identity)

    raw = "http://localhost:9876/oauth2callback?state=state-1&code=4/abc"
    message = asyncio.run(setup._complete_google_code(AsyncMock(), "U_OWNER", raw))

    assert "connected as me@example.com" in message
    assert db.kv_get("config:google_access_token") == "at"
    assert db.kv_get("config:google_refresh_token") == "rt"
    assert db.kv_get("config:google_email") == "me@example.com"
    assert db.kv_get("config:google_oauth_state") is None
    assert db.kv_get("cache:google_access_token") == "at"


def test_google_code_explains_a_disabled_calendar_api(tmp_path, monkeypatch):
    setup, _db = _google_setup_runtime(tmp_path, monkeypatch)

    async def fake_exchange(**kwargs):
        return {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_in": 3600,
            "scope": " ".join(
                [
                    "https://www.googleapis.com/auth/calendar",
                    "https://www.googleapis.com/auth/gmail.modify",
                    "https://www.googleapis.com/auth/drive",
                    "https://www.googleapis.com/auth/tasks",
                ]
            ),
        }

    async def fake_identity(token):
        return {
            "email": "me@example.com",
            "calendar_ok": False,
            "checks": {
                "calendar": {
                    "ok": False,
                    "hint": "turned off in the Google Cloud project",
                    "url": "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com",
                },
                "gmail": {"ok": True, "hint": "", "url": ""},
                "drive": {"ok": True, "hint": "", "url": ""},
                "docs": {"ok": True, "hint": "", "url": ""},
                "sheets": {"ok": True, "hint": "", "url": ""},
                "tasks": {"ok": True, "hint": "", "url": ""},
            },
        }

    monkeypatch.setattr(setup, "exchange_code", fake_exchange)
    monkeypatch.setattr(setup, "fetch_identity", fake_identity)

    raw = "http://localhost:9876/oauth2callback?state=state-1&code=4/abc"
    message = asyncio.run(setup._complete_google_code(AsyncMock(), "U_OWNER", raw))

    assert "connected as me@example.com" in message
    assert "calendar failed" in message
    assert "gmail works" in message
    assert "Google Calendar API" in message
    assert "turned off in the Google Cloud project" in message
    assert "calendar-json.googleapis.com" in message


def test_google_health_reports_each_api(tmp_path, monkeypatch):
    setup, db = _google_setup_runtime(tmp_path, monkeypatch)
    db.kv_set("config:google_access_token", "at")
    db.kv_set("config:google_email", "me@example.com")

    async def fake_checks(token):
        assert token == "at"
        return {
            "calendar": {
                "ok": False,
                "hint": "turned off in the Google Cloud project",
                "url": "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com",
            },
            "gmail": {"ok": True, "hint": "", "url": ""},
            "drive": {"ok": True, "hint": "", "url": ""},
        }

    monkeypatch.setattr(setup, "check_apis", fake_checks)
    text = asyncio.run(setup._google_health_text())

    assert "(me@example.com)" in text
    assert "Google Calendar API" in text
    assert "turned off" in text
    assert "enable it" in text
    assert "Gmail API: :white_check_mark: working" in text


def test_google_code_hints_at_a_used_code(tmp_path, monkeypatch):
    setup, _db = _google_setup_runtime(tmp_path, monkeypatch)

    async def fake_exchange(**kwargs):
        raise GoogleOAuthError("Google rejected the authorization (400): invalid_grant")

    monkeypatch.setattr(setup, "exchange_code", fake_exchange)
    raw = "http://localhost:9876/oauth2callback?state=state-1&code=4/abc"
    message = asyncio.run(setup._complete_google_code(AsyncMock(), "U_OWNER", raw))

    assert "already used or expired" in message
    assert "setup google link" in message


def test_google_code_rejects_stale_state(tmp_path, monkeypatch):
    setup, db = _google_setup_runtime(tmp_path, monkeypatch, state="new-state")
    raw = "http://localhost:9876/oauth2callback?state=old-state&code=4/abc"
    message = asyncio.run(setup._complete_google_code(AsyncMock(), "U_OWNER", raw))

    assert "older setup attempt" in message
    assert db.kv_get("config:google_access_token") is None


def test_status_understands_access_token_only(tmp_path):
    settings = SimpleNamespace(
        google_client_id=None,
        google_client_secret=None,
        google_refresh_token=None,
        google_access_token="temporary",
        google_redirect_uri="http://localhost:9876/oauth2callback",
        mac_bridge_url=None,
        mac_bridge_token=None,
        github_username=None,
        github_token=None,
        repo_url=None,
        imap_host=None,
        imap_port=993,
        imap_user=None,
        imap_password=None,
        slack_owner_token=None,
        slack_owner_cookie=None,
    )
    text = integrations.setup_status_text(None, settings)
    assert "access token configured" in text


def test_setup_panel_has_advanced_areas():
    blocks = integrations.setup_panel_blocks()
    values = {
        element["value"]
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements") or []
    }
    assert {"ai", "voice", "images", "welcome", "fallback", "watchers", "storage", "channels"} <= values


def test_secret_config_writes_are_blocked(tmp_path):
    from bot.ai.tools import Toolbox, ToolContext

    db = Database(tmp_path / "secrets.db")
    db.init()
    settings = MagicMock()
    box = Toolbox(settings)
    ctx = ToolContext(
        db=db,
        settings=settings,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=True,
        is_admin=True,
        approval_token="test",
    )

    result = asyncio.run(
        box.execute(
            "bot_config",
            {"action": "set", "key": "github_token", "value": "ghp_secret"},
            ctx,
        )
    )
    assert "secrets can't be set in chat" in result
    assert "setup github" in result
    assert db.kv_get("config:github_token") is None


def _setup_settings(**overrides):
    settings = SimpleNamespace(
        ai_model="bot-model",
        ai_assistant_model="boi-model",
        ai_assistant_fast_model="boi-fast",
        ai_assistant_fast_fallback_model="boi-fast-fallback",
        ai_code_model="code-model",
        ai_embedding_model="embed-model",
        github_watch=False,
        github_watch_interval=3600,
        watch_github_notifications=False,
        watch_github_notifications_interval=600,
        watch_email=False,
        watch_email_interval=900,
        watch_email_limit=5,
        watch_urls=(),
        watch_url_interval=300,
        watch_url_timeout=15,
        memory_retention_days=180,
        sandbox_ttl_days=30,
        storage_min_free_gb=2.0,
        auto_join_channels=("C1",),
        tts_model="qwen/qwen3-tts",
        tts_voice="Aiden",
        tts_language="English",
        tts_style=None,
        tts_max_chars=500,
        tts_cost_per_1k_chars=0.02,
        transcribe_model="openai/gpt-audio",
        transcribe_fallback_model="google/gemini-2.5-flash",
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="google/gemini-2.5-flash-image",
        ai_image_cost_usd=0.04,
        ai_router_base_url="https://router.ssoggy.me/v1",
        ai_router_models=("kgw/kilo-auto/free",),
        ai_router_api_key=None,
        ai_router_supports_tools=False,
        welcome_public=True,
        welcome_message="welcome {user} to {channel}",
        welcome_dm="hey {user}",
        welcome_dm_enabled=False,
        welcome_dm_once=True,
        welcome_thread_reply=False,
        welcome_thread_text="hey {user} :wave:",
        welcome_ping="",
        welcome_ping_auto_add=False,
        welcome_ping_button=True,
        watched_channel_ids=("C1",),
        usergroup_id="S123",
        usergroup_prompt=True,
        usergroup_prompt_text="join the ping group?",
        usergroup_prompt_once=True,
        is_admin=lambda user_id: user_id == "U_OWNER",
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _modal_view(values=None, checked=None):
    state = {
        block_id: {"value": {"value": value}}
        for block_id, value in (values or {}).items()
    }
    for block_id, selected in (checked or {}).items():
        state[block_id] = {
            "value": {"selected_options": [{"value": item} for item in selected]}
        }
    return {"state": {"values": state}}


def test_advanced_config_modals_reflect_overrides(tmp_path, monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    db = Database(tmp_path / "config.db")
    db.init()
    db.kv_set("config:ai_model", "custom-model")
    db.kv_set("config:watch_urls", "https://example.com")
    db.kv_set("config:auto_join_channels", "C9")
    db.kv_set("config:tts_voice", "Aiden")
    db.kv_set("config:ai_router_model_tools", "kgw/kilo-auto/free=on")
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", _setup_settings())

    modals = {
        name: setup._config_modal(name)
        for name in ("ai", "voice", "images", "welcome", "fallback", "watchers", "storage", "channels")
    }
    assert modals["ai"]["callback_id"] == "setup_ai"
    assert modals["voice"]["callback_id"] == "setup_voice"
    assert modals["images"]["callback_id"] == "setup_images"
    assert modals["welcome"]["callback_id"] == "setup_welcome"
    assert modals["fallback"]["callback_id"] == "setup_fallback_ai"
    assert modals["watchers"]["callback_id"] == "setup_watchers"
    assert modals["storage"]["callback_id"] == "setup_storage"
    assert modals["channels"]["callback_id"] == "setup_channels"
    assert "custom-model" in json.dumps(modals["ai"])
    assert "https://example.com" in json.dumps(modals["watchers"])
    assert "C9" in json.dumps(modals["channels"])
    assert "Aiden" in json.dumps(modals["voice"])
    assert "kgw/kilo-auto/free=on" in json.dumps(modals["fallback"])
    assert setup._config_modal("unknown") is None


def test_advanced_config_submissions_write_overrides(tmp_path, monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    db = Database(tmp_path / "submit.db")
    db.init()
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", _setup_settings())

    class FakeClient:
        async def chat_postMessage(self, **kwargs):
            return SimpleNamespace(data={"ok": True})

    client = FakeClient()
    body = {"user": {"id": "U_OWNER"}}

    async def run():
        await setup.on_ai_submit(
            AsyncMock(),
            body,
            _modal_view(
                {"ai_model": "new-model", "ai_code_model": "-"},
                {"behavior": ["recaps", "ambient_ai"]},
            ),
            client,
        )
        await setup.on_voice_submit(
            AsyncMock(),
            body,
            {
                "state": {
                    "values": {
                        "tts_model": {"value": {"value": "qwen/qwen3-tts"}},
                        "tts_voice": {
                            "value": {"selected_option": {"value": "Aiden"}}
                        },
                        "tts_language": {
                            "value": {"selected_option": {"value": "French"}}
                        },
                        "tts_style": {"value": {"value": "speak slowly"}},
                        "tts_max_chars": {"value": {"value": "20"}},
                        "transcribe_model": {"value": {"value": "openai/gpt-audio"}},
                        "transcribe_fallback_model": {
                            "value": {"value": "google/gemini-2.5-flash"}
                        },
                    }
                }
            },
            client,
        )
        await setup.on_images_submit(
            AsyncMock(),
            body,
            {
                "state": {
                    "values": {
                        "imagine_model": {
                            "value": {
                                "selected_option": {
                                    "value": "google/gemini-nano-banana-2.1"
                                }
                            }
                        },
                        "imagine_fallback_model": {
                            "value": {
                                "selected_option": {
                                    "value": "google/gemini-3.1-flash-lite-image"
                                }
                            }
                        },
                        "imagine_cost_usd": {"value": {"value": "0.06"}},
                    }
                }
            },
            client,
        )
        await setup.on_welcome_submit(
            AsyncMock(),
            body,
            _modal_view(
                {
                    "watched_channel_ids": "C0123ABCD",
                    "welcome_message": "welcome {user}",
                    "welcome_override_channel": "C0123ABCD",
                    "welcome_override_message": "special welcome",
                },
                {"welcome_toggles": ["welcome_public"]},
            ),
            client,
        )
        await setup.on_fallback_ai_submit(
            AsyncMock(),
            body,
            _modal_view(
                {
                    "ai_router_base_url": "https://router.example/v1",
                    "ai_router_models": "kgw/kilo-auto/free\nbackup/model",
                    "ai_router_model_tools": "kgw/kilo-auto/free=on\nbackup/model=off",
                    "ai_router_api_key": "test-router-key",
                    "ai_jev_fallback_models": "oc/jev-1.13-free\nopenrouter/typesafe/jev-1.13",
                },
                {"ai_router_supports_tools": ["true"]},
            ),
            client,
        )
        await setup.on_watchers_submit(
            AsyncMock(),
            body,
            _modal_view(
                {
                    "watch_urls": "https://status.example.com",
                    "watch_email_interval": "30",
                },
                {"watchers": ["watch_email"]},
            ),
            client,
        )
        await setup.on_storage_submit(
            AsyncMock(),
            body,
            _modal_view(
                {
                    "memory_retention_days": "90",
                    "sandbox_ttl_days": "7",
                    "storage_min_free_gb": "1.5",
                }
            ),
            client,
        )
        await setup.on_channels_submit(
            AsyncMock(),
            body,
            _modal_view({"auto_join_channels": "C1,C2"}),
            client,
        )

    asyncio.run(run())

    assert db.kv_get("config:ai_model") == "new-model"
    assert db.kv_get("config:ai_code_model") is None
    assert db.kv_get("config:recaps") == "true"
    assert db.kv_get("config:ambient_ai") == "true"
    assert db.kv_get("config:welcomer") == "false"
    assert db.kv_get("config:tts_model") == "qwen/qwen3-tts"
    assert db.kv_get("config:tts_voice") == "Aiden"
    assert db.kv_get("config:tts_language") == "French"
    assert db.kv_get("config:tts_style") == "speak slowly"
    assert db.kv_get("config:tts_max_chars") == "50"
    assert db.kv_get("config:transcribe_model") == "openai/gpt-audio"
    assert (
        db.kv_get("config:transcribe_fallback_model")
        == "google/gemini-2.5-flash"
    )
    assert db.kv_get("config:imagine_model") == "google/gemini-nano-banana-2.1"
    assert (
        db.kv_get("config:imagine_fallback_model")
        == "google/gemini-3.1-flash-lite-image"
    )
    assert db.kv_get("config:imagine_cost_usd") == "0.06"
    assert db.kv_get("config:ai_router_base_url") == "https://router.example/v1"
    assert db.kv_get("config:ai_router_models") == "kgw/kilo-auto/free,backup/model"
    assert (
        db.kv_get("config:ai_router_model_tools")
        == "kgw/kilo-auto/free=on,backup/model=off"
    )
    assert db.kv_get("config:ai_router_api_key") == "test-router-key"
    assert (
        db.kv_get("config:ai_jev_fallback_models")
        == "oc/jev-1.13-free,openrouter/typesafe/jev-1.13"
    )
    assert db.kv_get("config:ai_router_supports_tools") == "true"
    assert db.kv_get("config:watched_channel_ids") == "C0123ABCD"
    assert db.kv_get("config:welcome_message") == "welcome {user}"
    assert db.kv_get("config:welcome_public") == "true"
    assert (
        db.kv_get("config:welcome_message:C0123ABCD")
        == "special welcome"
    )
    assert db.kv_get("config:watch_email") == "true"
    assert db.kv_get("config:watch_github_ci") == "false"
    assert db.kv_get("config:watch_urls") == "https://status.example.com"
    assert db.kv_get("config:watch_email_interval") == "60"
    assert db.kv_get("config:memory_retention_days") == "90"
    assert db.kv_get("config:sandbox_ttl_days") == "7"
    assert db.kv_get("config:storage_min_free_gb") == "1.5"
    assert db.kv_get("config:auto_join_channels") == "C1,C2"


def test_advanced_setup_rejects_non_admin(tmp_path, monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    db = Database(tmp_path / "admin.db")
    db.init()
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", _setup_settings())
    client = AsyncMock()

    async def run():
        await setup.on_storage_submit(
            AsyncMock(),
            {"user": {"id": "U_OTHER"}},
            _modal_view({"memory_retention_days": "5"}),
            client,
        )

    asyncio.run(run())
    assert db.kv_get("config:memory_retention_days") is None


def test_watcher_status_prefers_db_over_env_urls(tmp_path):
    settings = SimpleNamespace(
        github_watch=True,
        watch_github_notifications=False,
        watch_email=False,
        watch_urls=("https://env.example",),
    )
    assert integrations._active_watchers(None, settings) == [
        "github ci",
        "urls (1)",
    ]

    db = Database(tmp_path / "watchers.db")
    db.init()
    db.kv_set("config:watch_github_ci", "false")
    db.kv_set("config:watch_urls", "https://a.example,https://b.example")
    assert integrations._active_watchers(db, settings) == ["urls (2)"]


def test_speak_route_and_help():
    from bot.features import router

    handler, rest = router.resolve("speak hello there")
    assert handler is router.cmd_speak
    assert rest == "hello there"
    assert router.resolve("tts hi")[0] is router.cmd_speak


def test_setup_slash_panel_uses_ack(monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    monkeypatch.setattr(runtime, "settings", _setup_settings())
    ack = AsyncMock()
    client = AsyncMock()
    client.chat_postMessage = AsyncMock(
        return_value=SimpleNamespace(data={"ok": True, "ts": "1.2"})
    )

    async def run():
        await setup.cmd_setup(
            ack,
            {
                "text": "",
                "user_id": "U_OWNER",
                "channel_id": "D0BOI",
                "trigger_id": "trigger-1",
            },
            client,
        )

    asyncio.run(run())

    ack.assert_awaited_once()
    assert "DMs" in ack.await_args.kwargs["text"]
    assert "blocks" not in ack.await_args.kwargs
    client.chat_postMessage.assert_awaited_once()
    _, dm_kwargs = client.chat_postMessage.await_args
    assert dm_kwargs["channel"] == "U_OWNER"
    assert dm_kwargs["blocks"]
    client.chat_postEphemeral.assert_not_called()


def test_setup_chat_panel_dms_instead(monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    monkeypatch.setattr(runtime, "settings", _setup_settings())
    ack = AsyncMock()
    client = AsyncMock()
    client.chat_postMessage = AsyncMock(
        return_value=SimpleNamespace(data={"ok": True, "ts": "1.2"})
    )

    async def run():
        await setup.cmd_setup(
            ack,
            {
                "text": "",
                "user_id": "U_OWNER",
                "channel_id": "D0BOI",
                "trigger_id": "",
                "response_url": "",
            },
            client,
        )

    asyncio.run(run())

    ack.assert_awaited_once()
    client.chat_postMessage.assert_awaited_once()
    client.chat_postEphemeral.assert_not_called()


def test_setup_panel_action_ids_are_unique_per_block():
    blocks = integrations.setup_panel_blocks()
    action_blocks = [block for block in blocks if block.get("type") == "actions"]
    assert action_blocks
    for block in action_blocks:
        ids = [element["action_id"] for element in block["elements"]]
        assert len(ids) == len(set(ids)), ids


def test_setup_panel_values_survive_unique_action_ids():
    blocks = integrations.setup_panel_blocks()
    pairs = {
        (element["action_id"], element["value"])
        for block in blocks
        if block.get("type") == "actions"
        for element in block["elements"]
    }
    assert ("setup_open_ai", "ai") in pairs
    assert ("setup_open_google", "google") in pairs


def test_api_keys_modal_and_submit_store_a_google_api_key(tmp_path, monkeypatch):
    from bot.features import setup
    from bot.runtime import runtime

    db = Database(tmp_path / "api-keys.db")
    db.init()
    settings = MagicMock()
    settings.is_admin.return_value = True
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", settings)

    modal = setup._integration_modal("apis")
    assert modal is not None
    assert "google_api_key" in json.dumps(modal)

    view = {"state": {"values": {"google_api_key": {"value": {"value": "AIza-test"}}}}}
    asyncio.run(
        setup.on_apis_submit(
            AsyncMock(), {"user": {"id": "U_OWNER"}}, view, AsyncMock()
        )
    )
    assert db.kv_get("config:google_api_key") == "AIza-test"


def test_setup_status_escapes_mrkdwn_in_config_values(tmp_path):
    from bot.db import Database

    db = Database(tmp_path / "cfg.db")
    db.init()
    db.kv_set("config:google_client_id", "id")
    db.kv_set("config:google_client_secret", "secret")
    db.kv_set("config:google_refresh_token", "tok")
    db.kv_set("config:google_email", "a@b.c <@U999>")
    db.kv_set("config:github_username", "evil<!channel>")
    db.kv_set("config:github_token", "tok")
    db.kv_set("config:imap_host", "h <@U111>")
    db.kv_set("config:imap_user", "u <@U222>")
    db.kv_set("config:imap_password", "p")
    db.kv_set("config:mac_bridge_url", "http://x <@U333>")
    settings = SimpleNamespace(
        google_client_id=None,
        google_client_secret=None,
        google_refresh_token=None,
        google_access_token=None,
        google_redirect_uri=None,
        mac_bridge_url=None,
        mac_bridge_token=None,
        github_username=None,
        github_token=None,
        repo_url=None,
        imap_host=None,
        imap_port=993,
        imap_user=None,
        imap_password=None,
        slack_owner_token=None,
        slack_owner_cookie=None,
    )
    text = integrations.setup_status_text(db, settings)
    assert "<@U999>" not in text and "&lt;@U999&gt;" in text
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    assert "<@U111>" not in text and "<@U222>" not in text and "<@U333>" not in text


def test_current_setting_never_reveals_a_secret_key(tmp_path, monkeypatch):
    from bot.features import setup as setup_feature
    from bot.runtime import runtime

    db = Database(tmp_path / "s.db")
    db.init()
    db.kv_set("config:github_token", "xoxp-super-secret")
    db.kv_set("config:welcome_public", "true")
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(
        runtime, "settings", SimpleNamespace(welcome_public=True)
    )
    try:
        out = setup_feature._current_setting("github_token")
        assert "xoxp-super-secret" not in out
        assert "secret" in out
        assert setup_feature._current_setting("welcome_public") == "true"
        script = setup_feature.chat_setup_script("welcomer")
        assert script is not None and "xoxp-super-secret" not in script
    finally:
        monkeypatch.undo()
