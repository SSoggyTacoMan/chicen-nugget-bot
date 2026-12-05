import asyncio
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest

from bot import google_oauth


def test_build_auth_url_includes_offline_scopes_and_state():
    url = google_oauth.build_auth_url("client-1", "http://localhost/cb", state="abc")
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    assert url.startswith(google_oauth.GOOGLE_AUTH_URL)
    assert params["client_id"] == ["client-1"]
    assert params["redirect_uri"] == ["http://localhost/cb"]
    assert params["response_type"] == ["code"]
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert params["state"] == ["abc"]
    assert "calendar" in params["scope"][0]

    no_state = google_oauth.build_auth_url("client-1", "http://localhost/cb")
    assert "state" not in parse_qs(urlparse(no_state).query)


def test_parse_oauth_input_accepts_urls_codes_and_angle_brackets():
    assert google_oauth.parse_oauth_input("  <http://localhost:9876/?code=abc&state=xyz>  ") == (
        "abc",
        "xyz",
    )
    assert google_oauth.parse_oauth_input("http://localhost/?code=abc") == ("abc", "")
    assert google_oauth.parse_oauth_input("raw-code") == ("raw-code", "")
    assert google_oauth.parse_oauth_input("") == ("", "")


def test_normalize_token_response_defaults_and_validation():
    normalized = google_oauth.normalize_token_response(
        {"access_token": "token", "expires_in": "not-a-number"}
    )
    assert normalized == {
        "access_token": "token",
        "refresh_token": "",
        "expires_in": 3600,
        "scope": "",
        "token_type": "Bearer",
    }
    with pytest.raises(google_oauth.GoogleOAuthError):
        google_oauth.normalize_token_response({})


def test_exchange_code_requires_credentials_and_posts_the_right_payload(monkeypatch):
    async def run():
        with pytest.raises(google_oauth.GoogleOAuthError):
            await google_oauth.exchange_code(
                client_id="", client_secret="secret", code="code", redirect_uri="cb"
            )
        with pytest.raises(google_oauth.GoogleOAuthError):
            await google_oauth.exchange_code(
                client_id="id", client_secret="secret", code="", redirect_uri="cb"
            )

        request = AsyncMock(return_value={"access_token": "token"})
        monkeypatch.setattr(google_oauth, "_token_request", request)
        result = await google_oauth.exchange_code(
            client_id="id", client_secret="secret", code="code", redirect_uri="cb"
        )
        assert result["access_token"] == "token"
        payload = request.await_args.args[0]
        assert payload["grant_type"] == "authorization_code"
        assert payload["redirect_uri"] == "cb"

    asyncio.run(run())


def test_refresh_access_token_requires_all_values(monkeypatch):
    async def run():
        with pytest.raises(google_oauth.GoogleOAuthError):
            await google_oauth.refresh_access_token(
                client_id="id", client_secret="secret", refresh_token=""
            )

        request = AsyncMock(return_value={"access_token": "new"})
        monkeypatch.setattr(google_oauth, "_token_request", request)
        result = await google_oauth.refresh_access_token(
            client_id="id", client_secret="secret", refresh_token="refresh"
        )
        assert result["access_token"] == "new"
        assert request.await_args.args[0]["grant_type"] == "refresh_token"

    asyncio.run(run())


def test_missing_scopes_names_the_unticked_permissions():
    granted = (
        "https://www.googleapis.com/auth/calendar "
        "https://www.googleapis.com/auth/gmail.modify"
    )
    assert google_oauth.missing_scopes(granted) == [
        "Drive",
        "Tasks",
        "Contacts",
        "Search Console",
        "Analytics",
    ]
    assert google_oauth.missing_scopes("") == []
    assert google_oauth.missing_scopes(" ".join(google_oauth.SCOPES)) == []


def test_fetch_identity_reports_email_and_calendar(monkeypatch):
    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            if "gmail" in url:
                return Response(200, {"emailAddress": "a@example.com"})
            return Response(200, {"items": []})

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeHttp)
    identity = asyncio.run(google_oauth.fetch_identity("token"))
    assert identity["email"] == "a@example.com"
    assert identity["calendar_ok"] is True
    assert {name: check["ok"] for name, check in identity["checks"].items()} == {
        "calendar": True,
        "gmail": True,
        "drive": True,
        "docs": True,
        "sheets": True,
        "tasks": True,
        "slides": True,
        "contacts": True,
        "searchconsole": True,
        "analytics": True,
    }


def test_check_apis_explains_a_disabled_api(monkeypatch):
    activation = (
        "https://console.developers.google.com/apis/api/calendar-json.googleapis.com/"
        "overview?project=123"
    )

    class Response:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            if "calendarList" in url:
                return Response(
                    403,
                    {
                        "error": {
                            "code": 403,
                            "message": (
                                "Google Calendar API has not been used in project 123 "
                                f"before or it is disabled. Enable it by visiting {activation} "
                                "then retry."
                            ),
                            "status": "PERMISSION_DENIED",
                            "details": [
                                {
                                    "reason": "SERVICE_DISABLED",
                                    "metadata": {"service": "calendar-json.googleapis.com"},
                                }
                            ],
                        }
                    },
                )
            return Response(200, {})

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeHttp)
    checks = asyncio.run(google_oauth.check_apis("token"))
    assert checks["calendar"]["ok"] is False
    assert "turned off" in checks["calendar"]["hint"]
    assert checks["calendar"]["url"] == activation
    assert checks["gmail"]["ok"] is True
    assert checks["drive"]["ok"] is True


def test_check_apis_reports_a_missing_scope(monkeypatch):
    class Response:
        status_code = 403

        def json(self):
            return {
                "error": {
                    "code": 403,
                    "message": "Request had insufficient authentication scopes.",
                    "status": "PERMISSION_DENIED",
                    "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}],
                }
            }

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return Response()

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeHttp)
    checks = asyncio.run(google_oauth.check_apis("token"))
    assert "missing this permission" in checks["calendar"]["hint"]
    assert "setup google link" in checks["calendar"]["hint"]
    assert checks["calendar"]["url"] == ""


def test_fetch_identity_marks_a_rejected_token(monkeypatch):
    class Response:
        status_code = 401

        def json(self):
            return {}

    class UnauthorizedHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return Response()

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", UnauthorizedHttp)
    identity = asyncio.run(google_oauth.fetch_identity("token"))
    assert identity["email"] == ""
    assert identity["calendar_ok"] is False
    for check in identity["checks"].values():
        assert check["ok"] is False
        assert "rejected the saved token" in check["hint"]


def test_check_apis_survives_one_unreachable_api(monkeypatch):
    class Response:
        status_code = 200

        def json(self):
            return {"emailAddress": "a@example.com", "items": []}

    class FlakyHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            if "calendarList" in url:
                raise OSError("offline")
            return Response()

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FlakyHttp)
    checks = asyncio.run(google_oauth.check_apis("token"))
    assert checks["calendar"]["ok"] is False
    assert "could not reach Google" in checks["calendar"]["hint"]
    assert checks["gmail"]["ok"] is True
    assert checks["drive"]["ok"] is True
