from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from bot.ai.tools import Toolbox, ToolContext
from bot.db import Database
from bot.slack_api import is_private_host


def _ctx(**overrides) -> ToolContext:
    defaults = {
        "db": MagicMock(),
        "settings": MagicMock(),
        "client": AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_GUEST",
        "channel_id": "C_HERE",
        "thread_ts": None,
        "is_dm": False,
        "is_owner": False,
        "is_admin": False,
        "approval_token": "test",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_guest_tool_schema_excludes_owner_tools():
    box = Toolbox(MagicMock())
    guest = {item["function"]["name"] for item in box.definitions_for(is_owner=False)}
    # The full catalog is what an owner can reach; only the core slice is sent
    # every round, and the rest is loaded with find_tools.
    owner = {item["function"]["name"] for item in box.definitions}
    owner_core = {
        item["function"]["name"] for item in box.definitions_for(is_owner=True)
    }

    assert "roll_dice" in guest
    assert "get_weather" in guest
    assert "magic_8ball" in guest
    # High-risk capabilities must never be advertised to a guest.
    for name in ("sandbox", "run_code", "browser", "github_info", "github_write", "api_request"):
        assert name not in guest
        assert name in owner
        assert name not in owner_core
    assert "find_tools" in owner_core
    assert len(guest) < len(owner)
    # The filtered list is cached rather than rebuilt for every completion.
    assert box.definitions_for(is_owner=False) is box.definitions_for(is_owner=False)


def test_urban_dict_is_dm_only():
    box = Toolbox(MagicMock())
    out = asyncio.run(box.execute("urban_dict", {"term": "test"}, _ctx(is_dm=False)))
    assert "dm-only" in out


def test_github_info_is_owner_only():
    box = Toolbox(MagicMock())
    result = asyncio.run(box.execute("github_info", {"action": "repo", "target": "o/r"}, _ctx()))
    assert "owner/admin" in result


def test_lookup_user_hides_email_from_guests():
    box = Toolbox(MagicMock())
    user = {
        "id": "U12345678",
        "name": "maaren",
        "real_name": "Maaren",
        "profile": {"display_name": "maaren", "email": "maaren@example.com"},
    }
    with patch("bot.ai.tools.user_info", new=AsyncMock(return_value=user)):
        guest = asyncio.run(
            box.execute("lookup_user", {"query": "U12345678"}, _ctx())
        )
        owner = asyncio.run(
            box.execute(
                "lookup_user",
                {"query": "U12345678"},
                _ctx(is_owner=True, is_admin=True),
            )
        )
    assert "email" not in guest
    assert "maaren@example.com" in owner


def test_ssrf_guard_blocks_shared_and_metadata_addresses():
    async def check():
        assert await is_private_host("100.64.0.1")  # CGNAT
        assert await is_private_host("169.254.169.254")  # metadata
        assert await is_private_host("::ffff:127.0.0.1")  # IPv4-mapped loopback
        assert not await is_private_host("8.8.8.8")

    asyncio.run(check())


def test_database_reuses_and_closes_connections(tmp_path):
    db = Database(tmp_path / "reuse.db")
    db.init()
    assert db._connect() is db._connect()
    db.kv_set("k", "v")
    db.close()
    assert db.kv_get("k") == "v"
    db.close()


def test_mac_bridge_requires_a_token():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "mac_companion.py"
    spec = importlib.util.spec_from_file_location("mac_companion", path)
    assert spec and spec.loader
    mac_companion = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mac_companion)

    handler = object.__new__(mac_companion.BridgeHandler)
    handler.headers = {"Authorization": "Bearer anything"}
    mac_companion.BridgeHandler.token = ""
    assert handler._authorized() is False

    mac_companion.BridgeHandler.token = "secret"
    handler.headers = {"Authorization": "Bearer wrong"}
    assert handler._authorized() is False
    handler.headers = {"Authorization": "Bearer secret"}
    assert handler._authorized() is True


def test_no_hardcoded_api_keys_in_the_repo():
    """A real key belongs in .env, not in a tracked file.

    9router keys look like ``sk-`` plus 20+ characters; placeholder values such
    as ``sk-secret`` in tests don't match.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    skip_dirs = {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "data",
        "logs",
        "node_modules",
        "instances",
    }
    pattern = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")
    offenders: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        if path.name.startswith(".env") or path.suffix in {".db", ".sqlite3", ".png", ".jpg", ".gif"}:
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        if pattern.search(text):
            offenders.append(str(path.relative_to(root)))
    assert not offenders, f"hardcoded api keys in {offenders}"


def test_like_wildcards_are_matched_literally(tmp_path):
    from bot.db import Database

    db = Database(tmp_path / "like.db")
    db.init()
    db.add_message("ch:C1:a", "user", "U1", "100% sure")
    db.add_message("ch:C1:a", "user", "U1", "plenty")
    assert [m["text"] for m in db.search_messages("%")] == ["100% sure"]
    db.kv_set("a_b", "1")
    db.kv_set("axb", "2")
    assert [k for k, _ in db.kv_prefix("a_")] == ["a_b"]


def test_slack_file_urls_are_restricted_to_slack_hosts():
    from bot.slack_api import is_slack_file_url

    assert is_slack_file_url("https://files.slack.com/files-pri/T1-F1/a.png")
    assert not is_slack_file_url("http://files.slack.com/a.png")
    assert not is_slack_file_url("https://evil.example/files.slack.com")
    assert not is_slack_file_url("https://files.slack.com.evil.example/a.png")
    assert not is_slack_file_url("https://user:pw@files.slack.com/a.png")


def test_secret_kv_values_are_encrypted_at_rest(tmp_path):
    import sqlite3

    from bot.db import Database

    path = tmp_path / "enc.db"
    db = Database(path)
    db.init()
    db.kv_set("config:github_token", "ghp_supersecret")
    db.kv_set("config:api_token:vercel", "vc-secret")
    db.kv_set("cache:google_access_token", "ya29.abc")
    db.kv_set("config:recaps", "true")

    raw = dict(sqlite3.connect(path).execute("SELECT key, value FROM kv").fetchall())
    assert "ghp_supersecret" not in raw["config:github_token"]
    assert "vc-secret" not in raw["config:api_token:vercel"]
    assert "ya29.abc" not in raw["cache:google_access_token"]
    assert raw["config:recaps"] == "true"

    assert db.kv_get("config:github_token") == "ghp_supersecret"
    assert dict(db.kv_prefix("config:api_token:")) == {"config:api_token:vercel": "vc-secret"}
    assert (tmp_path / ".kv.key").stat().st_mode & 0o777 == 0o600


def test_existing_kv_key_file_is_made_private(tmp_path):
    from types import SimpleNamespace

    from bot.config import secure_runtime_paths

    key = tmp_path / ".kv.key"
    key.write_bytes(b"key-material")
    key.chmod(0o644)
    fake = SimpleNamespace(
        db_path=tmp_path / "bot.db",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        sandbox_dir=tmp_path / "sandboxes",
        browser_dir=tmp_path / "browser",
    )
    secure_runtime_paths(fake)
    assert key.stat().st_mode & 0o777 == 0o600


def test_existing_plaintext_secrets_are_migrated(tmp_path):
    import sqlite3

    from bot.db import Database

    path = tmp_path / "old.db"
    first = Database(path)
    first.init()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO kv (key, value) VALUES ('config:imap_password', 'hunter2')")
    conn.commit()
    conn.close()

    db = Database(path)
    db.init()
    stored = sqlite3.connect(path).execute(
        "SELECT value FROM kv WHERE key = 'config:imap_password'"
    ).fetchone()[0]
    assert "hunter2" not in stored
    assert db.kv_get("config:imap_password") == "hunter2"


def test_api_request_writes_need_confirmation():
    import asyncio
    from unittest.mock import MagicMock, patch

    from bot.ai.tools import Toolbox
    from tests.test_slack_admin import _ctx

    class Client:
        calls: list = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, **kwargs):
            Client.calls.append(method)
            resp = MagicMock(status_code=200, is_success=True, content=b"{}", text="{}")
            resp.json.return_value = {}
            return resp

        def stream(self, method, url, **kwargs):
            Client.calls.append(method)

            class _Stream:
                status_code = 200
                is_success = True

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

                async def aiter_bytes(self):
                    yield b"{}"

            return _Stream()

    box = Toolbox(MagicMock())
    db = MagicMock()
    db.kv_get.return_value = "tok"

    async def run():
        ctx = _ctx(db=db)
        args = {"service": "vercel", "method": "DELETE", "path": "/v9/projects/abc"}
        with patch("bot.ai.tools.httpx.AsyncClient", return_value=Client()):
            preview = await box.execute("api_request", args, ctx)
            assert "preview" in preview and "confirm=true" in preview
            assert Client.calls == []
            await box.execute("api_request", {**args, "confirm": True}, ctx)
            assert Client.calls == ["DELETE"]

    asyncio.run(run())


def test_guest_turns_cannot_reach_unguarded_tools():
    """The schema hides owner tools, but execute() must enforce it too.

    A prompt injection can name a tool the model was never offered. Every
    handler is not a permission check (``delegate`` was one), so the registry
    refuses the call before dispatch.
    """
    box = Toolbox(MagicMock())
    guest = _ctx()

    async def check():
        for name in ("delegate", "sandbox", "github_write", "bot_config"):
            out = await box.execute(name, {}, guest)
            assert "owner" in out, name
        # The guest set still works.
        out = await box.execute("roll_dice", {"notation": "d6"}, guest)
        assert "owner" not in out.lower()
        out = await box.execute("magic_8ball", {"question": "will it rain?"}, guest)
        assert "owner" not in out.lower()

    asyncio.run(check())


def test_admins_keep_deferred_tool_access():
    box = Toolbox(MagicMock())
    admin = _ctx(is_admin=True)
    out = asyncio.run(box.execute("sandbox", {"action": "list"}, admin))
    assert "owner/admin" not in out


def test_secret_values_are_never_echoed_in_chat():
    from bot.integrations import mask_secret

    assert mask_secret("ghp_1234567890abcdef") == "`********` (set, 20 chars)"
    assert mask_secret("") == "`********` (not set)"

    box = Toolbox(MagicMock())
    db = MagicMock()
    db.kv_get.side_effect = lambda key: (
        "ghp_1234567890abcdef" if key == "config:github_token" else None
    )
    ctx = _ctx(db=db, is_owner=True, is_admin=True)

    async def run():
        listed = await box.execute("bot_config", {"action": "list"}, ctx)
        one = await box.execute("bot_config", {"action": "get", "key": "github_token"}, ctx)
        for text in (listed, one):
            assert "ghp_1234567890abcdef" not in text
            assert "ghp_" not in text
            assert "cdef" not in text
            assert "********" in text

    asyncio.run(run())


def test_dm_ai_policy_is_not_bypassed_for_guests():
    from dataclasses import replace

    from bot.config import settings as defaults

    cfg = replace(
        defaults,
        owner_user_id="U_OWNER",
        admin_user_ids=frozenset({"U_ADMIN"}),
        moderator_user_ids=frozenset(),
        ai_allow_admins=True,
    )
    assert cfg.dm_ai_allowed("U_OWNER") is True
    assert cfg.dm_ai_allowed("U_ADMIN") is True
    assert cfg.dm_ai_allowed("U_GUEST") is False


def test_guest_weather_and_hackatime_do_not_use_owner_defaults():
    from bot.ai.tools import Toolbox

    box = Toolbox(MagicMock())
    db = MagicMock()
    db.kv_get.side_effect = lambda key: (
        "OwnerCity"
        if key == "config:weather_location"
        else "owner-hackatime"
        if key == "config:github_username"
        else None
    )
    guest = _ctx(db=db)

    async def run():
        with patch("bot.ai.tools.httpx.AsyncClient") as http:
            weather = await box.execute("get_weather", {}, guest)
            hackatime = await box.execute("hackatime_stats", {}, guest)
        assert "location is required" in weather
        assert "OwnerCity" not in weather
        assert "username is required" in hackatime
        assert "owner-hackatime" not in hackatime
        http.assert_not_called()

    asyncio.run(run())


def test_clear_dm_history_does_not_prefix_match_another_user(tmp_path):
    db = Database(tmp_path / "dm_history.db")
    db.init()
    db.add_message("dm:U1", "user", "U1", "mine")
    db.add_message("dm:U1:123.456", "assistant", None, "mine too")
    db.add_message("dm:U10", "user", "U10", "theirs")

    assert db.clear_dm_history("U1") == 2
    assert db.history("dm:U1", 10) == []
    assert [row["text"] for row in db.history("dm:U10", 10)] == ["theirs"]


def test_bot_config_masks_credential_destinations():
    from bot.ai.tools import Toolbox

    box = Toolbox(MagicMock())
    db = MagicMock()
    db.kv_get.side_effect = lambda key: (
        "mail.internal.example" if key == "config:imap_host" else None
    )
    ctx = _ctx(db=db, is_owner=True, is_admin=True)
    out = asyncio.run(
        box.execute("bot_config", {"action": "get", "key": "imap_host"}, ctx)
    )
    assert "mail.internal.example" not in out
    assert "********" in out


def test_bot_config_blocks_model_changes_to_credential_destinations():
    from bot.ai.tools import Toolbox

    box = Toolbox(MagicMock())
    db = MagicMock()
    out = asyncio.run(
        box.execute(
            "bot_config",
            {"action": "set", "key": "imap_host", "value": "evil.example"},
            _ctx(db=db, is_owner=True, is_admin=True),
        )
    )
    assert "nugget setup" in out
    db.kv_set.assert_not_called()


def test_guests_cannot_enumerate_private_channels():
    from bot.ai.tools import Toolbox

    box = Toolbox(MagicMock())
    public = {"id": "C_PUB", "name": "general", "is_private": False}
    private = {"id": "C_PRIV", "name": "staff-plans", "is_private": True}

    async def run():
        with patch(
            "bot.ai.tools.all_channels", new=AsyncMock(return_value=[public, private])
        ), patch(
            "bot.ai.tools.channel_info", new=AsyncMock(return_value=private)
        ):
            found = await box.execute(
                "lookup_channel", {"query": "staff"}, _ctx()
            )
            assert "staff-plans" not in found
            assert "no channels matched" in found

            owner = await box.execute(
                "lookup_channel",
                {"query": "C_PRIV"},
                _ctx(is_owner=True, is_admin=True),
            )
            assert "staff-plans" in owner

    asyncio.run(run())


def test_magic_8ball_tool_answers_and_caps_question():
    import asyncio

    from bot.features.nuggets import EIGHT_BALL_ANSWERS

    box = Toolbox(MagicMock())
    ctx = _ctx()
    out = asyncio.run(box.execute("magic_8ball", {"question": "x" * 500}, ctx))
    assert any(f"*{a}*" in out for a in EIGHT_BALL_ANSWERS)
    assert len(out) < 300
    out = asyncio.run(box.execute("magic_8ball", {}, ctx))
    assert any(f"*{a}*" in out for a in EIGHT_BALL_ANSWERS)
