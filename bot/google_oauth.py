"""Google OAuth helpers for chat-based setup.

The setup flow uses a desktop-client OAuth app and a loopback redirect. On a VPS
there is no browser on the server, so the owner opens the auth URL on their own
machine, approves access, then pastes the redirected URL (or just the `code`
parameter) back into Slack.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from bot.integrations import google_credentials
from bot.utils.text import redact_error

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_REDIRECT_URI = "http://localhost:9876/oauth2callback"

SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/analytics.readonly",
)

# Friendly names for the scopes the consent screen asks about. Google lets the
# owner untick individual scopes, so a token can come back without Calendar even
# though the link requested it.
SCOPE_LABELS: dict[str, str] = {
    "https://www.googleapis.com/auth/calendar": "Calendar",
    "https://www.googleapis.com/auth/gmail.modify": "Gmail",
    "https://www.googleapis.com/auth/drive": "Drive",
    "https://www.googleapis.com/auth/tasks": "Tasks",
    "https://www.googleapis.com/auth/contacts.readonly": "Contacts",
    "https://www.googleapis.com/auth/webmasters.readonly": "Search Console",
    "https://www.googleapis.com/auth/analytics.readonly": "Analytics",
}

API_SHORT_LABELS: dict[str, str] = {
    "calendar": "calendar",
    "gmail": "gmail",
    "drive": "drive",
    "docs": "docs",
    "sheets": "sheets",
    "tasks": "tasks",
    "slides": "slides",
    "contacts": "contacts",
    "searchconsole": "search console",
    "analytics": "analytics",
}

API_LABELS: dict[str, str] = {
    "calendar": "Google Calendar API",
    "gmail": "Gmail API",
    "drive": "Google Drive API",
    "docs": "Google Docs API",
    "sheets": "Google Sheets API",
    "tasks": "Google Tasks API",
    "slides": "Google Slides API",
    "contacts": "Google People API",
    "searchconsole": "Google Search Console API",
    "analytics": "Google Analytics Data API",
}

API_ENABLE_URLS: dict[str, str] = {
    "calendar": "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com",
    "gmail": "https://console.cloud.google.com/apis/library/gmail.googleapis.com",
    "drive": "https://console.cloud.google.com/apis/library/drive.googleapis.com",
    "docs": "https://console.cloud.google.com/apis/library/docs.googleapis.com",
    "sheets": "https://console.cloud.google.com/apis/library/sheets.googleapis.com",
    "tasks": "https://console.cloud.google.com/apis/library/tasks.googleapis.com",
    "slides": "https://console.cloud.google.com/apis/library/slides.googleapis.com",
    "contacts": "https://console.cloud.google.com/apis/library/people.googleapis.com",
    "searchconsole": "https://console.cloud.google.com/apis/library/searchconsole.googleapis.com",
    "analytics": "https://console.cloud.google.com/apis/library/analyticsdata.googleapis.com",
}

# One cheap call per API. A 403 here is usually a disabled API in the Cloud
# project or a scope the owner unticked on the consent screen. Docs and Sheets
# have no read-only probe, so a 400/404 for a well-formed fake id means the API
# is on and the scope was granted.
_PROBE_ID = "1" * 44
_API_CHECKS: tuple[tuple[str, str, dict[str, str], frozenset[int]], ...] = (
    (
        "calendar",
        "https://www.googleapis.com/calendar/v3/users/me/calendarList",
        {"maxResults": "1"},
        frozenset({200}),
    ),
    (
        "gmail",
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        {},
        frozenset({200}),
    ),
    (
        "drive",
        "https://www.googleapis.com/drive/v3/about",
        {"fields": "user"},
        frozenset({200}),
    ),
    (
        "docs",
        f"https://docs.googleapis.com/v1/documents/{_PROBE_ID}",
        {},
        frozenset({200, 400, 404}),
    ),
    (
        "sheets",
        f"https://sheets.googleapis.com/v4/spreadsheets/{_PROBE_ID}",
        {},
        frozenset({200, 400, 404}),
    ),
    (
        "tasks",
        "https://tasks.googleapis.com/tasks/v1/users/@me/lists",
        {"maxResults": "1"},
        frozenset({200}),
    ),
    (
        "slides",
        f"https://slides.googleapis.com/v1/presentations/{_PROBE_ID}",
        {},
        frozenset({200, 400, 404}),
    ),
    (
        "contacts",
        "https://people.googleapis.com/v1/people:searchContacts",
        {"query": "a", "readMask": "names", "pageSize": "1"},
        frozenset({200}),
    ),
    (
        "searchconsole",
        "https://www.googleapis.com/webmasters/v3/sites",
        {},
        frozenset({200}),
    ),
    (
        "analytics",
        "https://analyticsdata.googleapis.com/v1beta/properties/0/metadata",
        {},
        frozenset({200, 400, 404}),
    ),
)

_URL_RE = re.compile(r"https://console\.(?:developers|cloud)\.google\.com/\S+")


class GoogleOAuthError(RuntimeError):
    """A setup error safe to show the owner (never contains tokens)."""


def build_auth_url(client_id: str, redirect_uri: str, state: str = "") -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    }
    if state:
        params["state"] = state
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def missing_scopes(granted: str) -> list[str]:
    """Return the friendly names of requested scopes the token did not get."""
    granted_set = {part.strip() for part in (granted or "").split() if part.strip()}
    if not granted_set:
        return []
    return [label for scope, label in SCOPE_LABELS.items() if scope not in granted_set]


def parse_oauth_input(raw: str) -> tuple[str, str]:
    """Return (code, state) from a raw code or the full redirected URL.

    Google shows a browser error page after redirecting to localhost. The URL in
    the address bar still contains the code, so the owner can paste that.
    """
    value = (raw or "").strip().strip("<>").strip()
    if not value:
        return "", ""
    if "code=" in value:
        query = urlparse(value).query or value.partition("?")[2]
        params = parse_qs(query)
        code = (params.get("code") or [""])[0].strip()
        state = (params.get("state") or [""])[0].strip()
        return code, state
    return value, ""


def normalize_token_response(data: dict[str, Any]) -> dict[str, Any]:
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise GoogleOAuthError("Google did not return an access token.")
    try:
        expires_in = int(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    return {
        "access_token": access_token,
        "refresh_token": str(data.get("refresh_token") or ""),
        "expires_in": expires_in,
        "scope": str(data.get("scope") or ""),
        "token_type": str(data.get("token_type") or "Bearer"),
    }


async def _token_request(payload: dict[str, str]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            response = await http.post(GOOGLE_TOKEN_URL, data=payload)
    except Exception as exc:
        # httpx errors can embed the request URL; never echo it raw
        raise GoogleOAuthError(f"could not reach Google: {redact_error(str(exc), 160)}") from exc
    if response.status_code != 200:
        detail = ""
        try:
            body = response.json()
            detail = redact_error(
                str(body.get("error_description") or body.get("error") or ""), 200
            )
        except Exception:  # noqa: BLE001
            # never log the raw body: it could echo a secret sent in the request
            detail = ""
        raise GoogleOAuthError(
            f"Google rejected the authorization ({response.status_code})"
            + (f": {detail}" if detail else ".")
        )
    try:
        return response.json()
    except Exception as exc:
        raise GoogleOAuthError("Google returned an unreadable token response.") from exc


async def exchange_code(
    *, client_id: str, client_secret: str, code: str, redirect_uri: str
) -> dict[str, Any]:
    if not client_id or not client_secret:
        raise GoogleOAuthError("Google client id and secret are required.")
    if not code:
        raise GoogleOAuthError("The authorization code is missing.")
    data = await _token_request(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    )
    return normalize_token_response(data)


async def refresh_access_token(
    *, client_id: str, client_secret: str, refresh_token: str
) -> dict[str, Any]:
    if not (client_id and client_secret and refresh_token):
        raise GoogleOAuthError("Google refresh credentials are incomplete.")
    data = await _token_request(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    )
    return normalize_token_response(data)


async def google_access_token(db, settings) -> str | None:
    """A usable access token, refreshing and caching one when possible."""
    creds = google_credentials(db, settings)
    token = creds["access_token"]
    if not (creds["refresh_token"] and creds["client_id"] and creds["client_secret"]):
        return token or None

    cached = db.kv_get("cache:google_access_token") if db else None
    cached_exp = db.kv_get("cache:google_token_exp") if db else None
    if isinstance(cached, str) and cached and isinstance(cached_exp, str) and cached_exp:
        try:
            if float(cached_exp) > time.time() + 60:
                return cached
        except ValueError:
            pass
    try:
        refreshed = await refresh_access_token(
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            refresh_token=creds["refresh_token"],
        )
    except GoogleOAuthError as exc:
        logger.warning("google token refresh failed: %s", exc)
        return token or None
    if db:
        db.kv_set("cache:google_access_token", refreshed["access_token"])
        db.kv_set(
            "cache:google_token_exp",
            str(time.time() + int(refreshed["expires_in"])),
        )
    return refreshed["access_token"]


def _error_body(response: Any) -> dict[str, Any]:
    try:
        payload = response.json() or {}
    except Exception:  # noqa: BLE001
        return {}
    error = payload.get("error")
    return error if isinstance(error, dict) else {}


def _first_url(text: str) -> str:
    match = _URL_RE.search(text or "")
    return match.group(0).rstrip(".,);\"'") if match else ""


def _failure(name: str, status: int, error: dict[str, Any]) -> tuple[str, str]:
    """A short human reason plus an optional link that fixes it."""
    message = str(error.get("message") or "").strip()
    reasons = " ".join(
        [str(error.get("status") or "")]
        + [
            str(item.get("reason") or "")
            for item in error.get("errors") or []
            if isinstance(item, dict)
        ]
        + [
            str(item.get("reason") or "")
            for item in error.get("details") or []
            if isinstance(item, dict)
        ]
    ).upper()
    lowered = message.lower()

    if status == 403 and (
        "SERVICE_DISABLED" in reasons
        or "has not been used in project" in lowered
        or "is disabled" in lowered
    ):
        url = _first_url(message) or API_ENABLE_URLS.get(name, "")
        return ("turned off in the Google Cloud project", url)
    if status in {401, 403} and (
        "INSUFFICIENT" in reasons
        or "insufficient" in lowered
        or "scope" in lowered
    ):
        return (
            "the authorization is missing this permission. reconnect with "
            "`/nugget setup google link` and tick every checkbox on Google's screen",
            "",
        )
    if status == 401:
        return ("Google rejected the saved token. reconnect with `/nugget setup google link`", "")
    if status == 403:
        return ("Google refused the request (403) for this account", "")
    if status == 404:
        return ("not available for this account", API_ENABLE_URLS.get(name, ""))
    if message:
        return (message[:200], "")
    return ("the check returned no usable response", "")


async def check_apis(access_token: str) -> dict[str, dict[str, Any]]:
    """Check each Google API with one cheap call.

    The Gmail profile carries the account address, so the setup flow gets the
    identity from here instead of asking for another scope.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    results: dict[str, dict[str, Any]] = {}
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as http:
            for name, url, params, ok_statuses in _API_CHECKS:
                try:
                    response = await http.get(url, params=params or None)
                except Exception as exc:  # noqa: BLE001
                    results[name] = {
                        "ok": False,
                        "status": 0,
                        "hint": f"could not reach Google ({redact_error(str(exc), 160)})",
                        "url": "",
                    }
                    continue
                if response.status_code in ok_statuses:
                    entry: dict[str, Any] = {
                        "ok": True,
                        "status": response.status_code,
                        "hint": "",
                        "url": "",
                    }
                    if name == "gmail":
                        try:
                            entry["email"] = str(
                                (response.json() or {}).get("emailAddress") or ""
                            )
                        except Exception:  # noqa: BLE001
                            entry["email"] = ""
                    results[name] = entry
                    continue
                hint, fix = _failure(
                    API_LABELS[name], response.status_code, _error_body(response)
                )
                results[name] = {
                    "ok": False,
                    "status": response.status_code,
                    "hint": hint,
                    "url": fix,
                }
    except Exception as exc:  # noqa: BLE001
        raise GoogleOAuthError(f"Google API check failed: {redact_error(str(exc), 160)}") from exc
    return results


async def fetch_identity(access_token: str) -> dict[str, Any]:
    """Return the connected account's email and a health check per API."""
    checks = await check_apis(access_token)
    gmail = checks.get("gmail") or {}
    return {
        "email": str(gmail.get("email") or ""),
        "name": "",
        "calendar_ok": bool((checks.get("calendar") or {}).get("ok")),
        "checks": checks,
    }
