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
            if "userinfo" in url:
                return Response(200, {"email": "a@example.com", "name": "A"})
            return Response(200, {"items": []})

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeHttp)
    identity = asyncio.run(google_oauth.fetch_identity("token"))
    assert identity == {"email": "a@example.com", "name": "A", "calendar_ok": True}


def test_fetch_identity_surfaces_profile_and_network_errors(monkeypatch):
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
    with pytest.raises(google_oauth.GoogleOAuthError) as exc:
        asyncio.run(google_oauth.fetch_identity("token"))
    assert "profile check failed (401)" in str(exc.value)

    class BrokenHttp(UnauthorizedHttp):
        async def get(self, url, **kwargs):
            raise OSError("offline")

    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", BrokenHttp)
    with pytest.raises(google_oauth.GoogleOAuthError) as exc:
        asyncio.run(google_oauth.fetch_identity("token"))
    assert "Google API check failed" in str(exc.value)
