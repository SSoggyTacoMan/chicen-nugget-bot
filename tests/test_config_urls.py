"""URL validation for config keys: helpers plus the /nugget config set path."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from bot.db import Database
from bot.features.commands import cmd_config
from bot.runtime import runtime
from bot.utils.text import check_http_url, check_repo_url


def test_check_http_url_rules():
    assert check_http_url("https://api.example.com/v1") is None
    assert check_http_url("http://localhost:8080") is None
    assert check_http_url("http://localhost:8080", https_only=True) is not None
    assert check_http_url("http://192.168.1.5:8080", http_loopback_only=True) is not None
    assert check_http_url("http://192.168.1.5:8080") is None
    assert check_http_url("http://localhost:9876/oauth2callback", http_loopback_only=True) is None
    assert check_http_url("http://[::1]:9876/x", http_loopback_only=True) is None
    assert check_http_url("file:///etc/passwd") is not None
    assert check_http_url("gopher://host/") is not None
    assert check_http_url("https://user:pass@host") is not None
    assert check_http_url("notaurl") is not None
    assert check_http_url("") is not None


def test_check_repo_url_rules():
    assert check_repo_url("owner/repo") is None
    assert check_repo_url("https://github.com/owner/repo") is None
    assert check_repo_url("") is not None
    assert check_repo_url("--upload-pack=evil") is not None
    assert check_repo_url("https://h/;rm -rf /") is not None
    assert check_repo_url("https://h/repo extra") is not None
    assert check_repo_url("file:///repo") is not None


def test_cmd_config_validates_url_keys(tmp_path):
    db = Database(str(tmp_path / "urls.db"))
    db.init()
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = MagicMock()
    runtime.settings.owner_user_id = "U_OWNER"
    runtime.settings.is_admin.side_effect = lambda uid: uid in {"U_OWNER", "U_ADMIN"}
    runtime.settings.private_access = lambda uid: uid == "U_OWNER"
    said: list[str] = []

    async def say(client, command, text, ephemeral=True):
        said.append(text)

    async def run(user, text):
        with patch("bot.features.commands._say", new=say):
            await cmd_config(
                AsyncMock(), {"user_id": user, "text": text, "channel_id": "C1"}, AsyncMock()
            )
        return said[-1]

    try:
        # watch_urls is admin-settable and must be https links
        asyncio.run(run("U_ADMIN", "watch_urls https://a.example/page, https://b.example"))
        assert db.kv_get("config:watch_urls") == "https://a.example/page,https://b.example"
        reply = asyncio.run(run("U_ADMIN", "watch_urls http://a.example"))
        assert "https" in reply
        assert db.kv_get("config:watch_urls") == "https://a.example/page,https://b.example"
        reply = asyncio.run(run("U_ADMIN", "watch_urls off"))
        assert "cleared" in reply
        assert db.kv_get("config:watch_urls") == ""

        # mac_bridge_url is owner-only; plain http only on loopback; off clears
        reply = asyncio.run(run("U_ADMIN", "mac_bridge_url http://localhost:8181"))
        assert "only the owner" in reply
        assert db.kv_get("config:mac_bridge_url") is None
        reply = asyncio.run(run("U_OWNER", "mac_bridge_url http://192.168.1.50:8181"))
        assert "loopback" in reply
        assert db.kv_get("config:mac_bridge_url") is None
        asyncio.run(run("U_OWNER", "mac_bridge_url http://localhost:8181"))
        assert db.kv_get("config:mac_bridge_url") == "http://localhost:8181"
        reply = asyncio.run(run("U_OWNER", "mac_bridge_url off"))
        assert "cleared" in reply
        assert db.kv_get("config:mac_bridge_url") == ""

        # ai_router_base_url: no non-web schemes, no embedded credentials
        reply = asyncio.run(run("U_OWNER", "ai_router_base_url file:///etc/passwd"))
        assert "http(s)" in reply
        reply = asyncio.run(run("U_OWNER", "ai_router_base_url https://u:p@host/v1"))
        assert "credentials" in reply
        asyncio.run(run("U_OWNER", "ai_router_base_url https://router.example/v1"))
        assert db.kv_get("config:ai_router_base_url") == "https://router.example/v1"

        # repo_url: shorthand or http(s) URL, never option-injection
        reply = asyncio.run(run("U_OWNER", "repo_url --upload-pack=evil"))
        assert "repo_url" in reply
        assert db.kv_get("config:repo_url") is None
        asyncio.run(run("U_OWNER", "repo_url owner/repo"))
        assert db.kv_get("config:repo_url") == "owner/repo"

        # google_redirect_uri: https, or http on loopback for desktop clients
        reply = asyncio.run(run("U_OWNER", "google_redirect_uri http://169.254.1.1/cb"))
        assert "loopback" in reply
        asyncio.run(run("U_OWNER", "google_redirect_uri http://localhost:9876/oauth2callback"))
        assert db.kv_get("config:google_redirect_uri") == "http://localhost:9876/oauth2callback"
        asyncio.run(run("U_OWNER", "google_redirect_uri https://example.com/cb"))
        assert db.kv_get("config:google_redirect_uri") == "https://example.com/cb"
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()
