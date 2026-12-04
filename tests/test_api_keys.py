from types import SimpleNamespace

from bot import api_keys
from bot.db import Database


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "api_keys.db"))
    db.init()
    return db


def test_api_service_lookup_is_case_and_space_insensitive():
    assert api_keys.api_service(" Notion ")["base"] == "https://api.notion.com/v1"
    assert api_keys.api_service("missing") is None
    assert api_keys.api_service("") is None


def test_env_token_wins_over_the_database(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.kv_set("config:api_token:vercel", "db-token")
    monkeypatch.setenv("VERCEL_TOKEN", " env-token ")
    assert api_keys.api_token(db, SimpleNamespace(), "vercel") == "env-token"

    monkeypatch.delenv("VERCEL_TOKEN")
    assert api_keys.api_token(db, SimpleNamespace(), "vercel") == "db-token"
    assert api_keys.api_token(db, SimpleNamespace(), "nope") == ""
    assert api_keys.api_token(None, SimpleNamespace(), "vercel") == ""


def test_key_status_reports_each_known_service(tmp_path, monkeypatch):
    db = _db(tmp_path)
    for service in api_keys.API_SERVICES:
        preset = api_keys.api_service(service) or {}
        if preset.get("env"):
            monkeypatch.delenv(str(preset["env"]), raising=False)
    db.kv_set("config:api_token:linear", "linear-token")

    status = api_keys.api_key_status(db, SimpleNamespace())
    assert set(status) == set(api_keys.API_SERVICES)
    assert status["linear"] is True
    assert status["vercel"] is False


def test_save_api_token_stores_and_clears_known_services(tmp_path):
    db = _db(tmp_path)
    api_keys.save_api_token(db, "sentry", "  secret  ")
    assert db.kv_get("config:api_token:sentry") == "secret"

    api_keys.save_api_token(db, "sentry", "   ")
    assert db.kv_get("config:api_token:sentry") is None

    # Unknown services and a missing database are ignored.
    api_keys.save_api_token(db, "unknown", "secret")
    assert db.kv_get("config:api_token:unknown") is None
    api_keys.save_api_token(None, "sentry", "secret")


def test_auth_headers_match_the_service_style():
    assert api_keys.auth_headers("vercel", "abc") == {"Authorization": "Bearer abc"}
    assert api_keys.auth_headers("linear", "abc") == {"Authorization": "abc"}
    assert api_keys.auth_headers("anthropic", "abc") == {
        "anthropic-version": "2023-06-01",
        "x-api-key": "abc",
    }
    assert api_keys.auth_headers("notion", "abc") == {
        "Notion-Version": "2022-06-28",
        "Authorization": "Bearer abc",
    }
    # Unknown services fall back to bearer auth.
    assert api_keys.auth_headers("unknown", "abc") == {"Authorization": "Bearer abc"}
