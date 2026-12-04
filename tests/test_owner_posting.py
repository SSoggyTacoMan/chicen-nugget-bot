import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import owner_posting
from bot.db import Database
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "owner.db"))
    db.init()
    return db


def test_save_owner_credentials_sets_and_clears_both_values(tmp_path):
    db = _db(tmp_path)
    owner_posting.save_owner_credentials(db, token=" xoxp-1 ", cookie=" d-cookie ")
    assert db.kv_get("config:slack_owner_token") == "xoxp-1"
    assert db.kv_get("config:slack_owner_cookie") == "d-cookie"

    owner_posting.save_owner_credentials(db, token="", cookie="")
    assert db.kv_get("config:slack_owner_token") is None
    assert db.kv_get("config:slack_owner_cookie") is None

    # A missing database is a no-op rather than an error.
    owner_posting.save_owner_credentials(None, token="xoxp-1")


def test_validate_owner_token_rejects_missing_and_wrong_token_kinds():
    async def run():
        settings = SimpleNamespace(owner_user_id="U_OWNER")
        no_token = await owner_posting.validate_owner_token(
            token=" ", cookie="", settings=settings
        )
        assert "no owner token" in no_token.error
        assert no_token.client is None

        bot_token = await owner_posting.validate_owner_token(
            token="xoxb-bot", cookie="", settings=settings
        )
        assert "bot token" in bot_token.error

        missing_cookie = await owner_posting.validate_owner_token(
            token="xoxc-user", cookie="", settings=settings
        )
        assert "cookie" in missing_cookie.error

    asyncio.run(run())


def test_validate_owner_token_checks_the_slack_identity(monkeypatch):
    class FakeClient:
        def __init__(self, token, headers):
            self.token = token
            self.headers = headers
            self.response = {"user_id": "U_OWNER", "user": "owner"}

        async def auth_test(self):
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

    monkeypatch.setattr(owner_posting, "AsyncWebClient", FakeClient)
    settings = SimpleNamespace(owner_user_id="U_OWNER")

    async def run():
        ok = await owner_posting.validate_owner_token(
            token="xoxp-token", cookie="", settings=settings, quiet=True
        )
        assert ok.error == ""
        assert ok.user_id == "U_OWNER"
        assert ok.client is not None
        assert ok.client.token == "xoxp-token"

        xoxc = await owner_posting.validate_owner_token(
            token="xoxc-token", cookie="d-cookie", settings=settings, quiet=True
        )
        assert xoxc.client.headers == {"Cookie": "d=d-cookie"}

    asyncio.run(run())


def test_validate_owner_token_errors_are_safe_and_descriptive(monkeypatch):
    class RejectingClient:
        def __init__(self, token, headers):
            pass

        async def auth_test(self):
            raise RuntimeError("invalid_auth")

    class WrongOwnerClient:
        def __init__(self, token, headers):
            pass

        async def auth_test(self):
            return {"user_id": "U_SOMEONE_ELSE"}

    settings = SimpleNamespace(owner_user_id="U_OWNER")

    async def run():
        monkeypatch.setattr(owner_posting, "AsyncWebClient", RejectingClient)
        rejected = await owner_posting.validate_owner_token(
            token="xoxp-bad", cookie="", settings=settings, quiet=True
        )
        assert "Slack rejected" in rejected.error
        assert rejected.client is None

        monkeypatch.setattr(owner_posting, "AsyncWebClient", WrongOwnerClient)
        wrong = await owner_posting.validate_owner_token(
            token="xoxp-wrong", cookie="", settings=settings, quiet=True
        )
        assert "not the configured owner" in wrong.error
        assert wrong.client is None

    asyncio.run(run())


def test_activate_owner_posting_updates_and_clears_runtime(monkeypatch, tmp_path):
    db = _db(tmp_path)
    settings = SimpleNamespace(owner_user_id="U_OWNER")
    old_client, old_user = runtime.owner_client, runtime.owner_user_id
    try:
        monkeypatch.setattr(
            owner_posting,
            "owner_token_config",
            lambda *_args, **_kwargs: {"token": "xoxp-token", "cookie": ""},
        )
        client = object()
        monkeypatch.setattr(
            owner_posting,
            "validate_owner_token",
            AsyncMock(
                return_value=owner_posting.OwnerPostingResult(
                    client=client, user_id="U_OWNER"
                )
            ),
        )
        result = asyncio.run(owner_posting.activate_owner_posting(db, settings))
        assert result.client is client
        assert runtime.owner_client is client
        assert runtime.owner_user_id == "U_OWNER"

        monkeypatch.setattr(
            owner_posting,
            "validate_owner_token",
            AsyncMock(
                return_value=owner_posting.OwnerPostingResult(error="bad token")
            ),
        )
        failed = asyncio.run(owner_posting.activate_owner_posting(db, settings))
        assert failed.error == "bad token"
        assert runtime.owner_client is None
        assert runtime.owner_user_id == ""
    finally:
        runtime.owner_client, runtime.owner_user_id = old_client, old_user


def test_deactivate_owner_posting_clears_runtime():
    old_client, old_user = runtime.owner_client, runtime.owner_user_id
    try:
        runtime.owner_client = object()
        runtime.owner_user_id = "U_OWNER"
        owner_posting.deactivate_owner_posting()
        assert runtime.owner_client is None
        assert runtime.owner_user_id == ""
    finally:
        runtime.owner_client, runtime.owner_user_id = old_client, old_user
