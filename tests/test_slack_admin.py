from __future__ import annotations

import asyncio
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

from bot.ai.tools import Toolbox, ToolContext


def _ctx(**overrides) -> ToolContext:
    defaults = {
        "db": MagicMock(),
        "settings": MagicMock(),
        "client": AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_OWNER",
        "channel_id": "C_HERE",
        "thread_ts": None,
        "is_dm": True,
        "is_owner": True,
        "is_admin": True,
        "approval_token": "test",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_search_slack_messages_files_and_local_fallback():
    box = Toolbox(MagicMock())
    user_client = MagicMock()
    user_client.search_messages = AsyncMock(
        return_value={
            "messages": {
                "matches": [
                    {
                        "text": "deploy is green",
                        "user": "U1",
                        "channel": {"id": "C1", "name": "dev"},
                        "permalink": "https://example.slack.com/archives/C1/p1",
                        "ts": "1.0",
                    }
                ]
            }
        }
    )
    user_client.search_files = AsyncMock(
        return_value={
            "files": {
                "matches": [
                    {
                        "name": "screenshot.png",
                        "filetype": "png",
                        "permalink": "https://files.example/screenshot.png",
                    }
                ]
            }
        }
    )
    user_client.search_all = AsyncMock(
        return_value={
            "messages": {"matches": [{"text": "hello", "channel": {"id": "C1"}}]},
            "files": {"matches": [{"name": "deck.pptx", "filetype": "pptx"}]},
        }
    )

    async def run():
        ctx = _ctx(user_client=user_client)
        messages = await box.execute("search_slack", {"query": "deploy"}, ctx)
        assert "deploy is green" in messages

        files = await box.execute(
            "search_slack", {"query": "screenshot", "kind": "files"}, ctx
        )
        assert "screenshot.png" in files

        everything = await box.execute(
            "search_slack", {"query": "hello", "kind": "all"}, ctx
        )
        assert "deck.pptx" in everything

        # No user session: local history is still searchable.
        local_ctx = _ctx(user_client=None)
        local_ctx.db.search_messages.return_value = [
            {
                "conversation": "ch:C1:1.0",
                "user_id": "U1",
                "text": "local note",
                "created_at": "today",
            }
        ]
        local = await box.execute("search_slack", {"query": "local"}, local_ctx)
        assert "local history" in local
        assert "local note" in local

        empty_ctx = _ctx(user_client=None)
        empty_ctx.db.search_messages.return_value = []
        empty = await box.execute("search_slack", {"query": "nope"}, empty_ctx)
        assert "no slack results" in empty

    asyncio.run(run())


def test_manage_channel_join_leave_list_and_create():
    box = Toolbox(MagicMock())

    async def run():
        client = AsyncMock()
        client.conversations_join = AsyncMock(return_value={"ok": True})
        client.conversations_leave = AsyncMock(return_value={"ok": True})
        client.conversations_create = AsyncMock(
            return_value={"channel": {"id": "C_NEW", "name": "new-room", "is_private": False}}
        )
        client.conversations_setTopic = AsyncMock(return_value={"ok": True})
        client.conversations_setPurpose = AsyncMock(return_value={"ok": True})
        client.conversations_invite = AsyncMock(return_value={"ok": True})
        client.conversations_kick = AsyncMock(return_value={"ok": True})
        client.pins_add = AsyncMock(return_value={"ok": True})
        client.pins_remove = AsyncMock(return_value={"ok": True})
        ctx = _ctx(client=client, is_dm=False)

        channel = {"id": "C1", "name": "dev", "is_member": False}
        with patch("bot.ai.tools.all_channels", AsyncMock(return_value=[channel])), \
             patch("bot.ai.tools.channel_info", AsyncMock(return_value={"id": "C1", "name": "dev"})):
            joined = await box.execute(
                "manage_channel", {"action": "join", "channel": "C1"}, ctx
            )
            assert "joined <#C1>" in joined
            client.conversations_join.assert_called_once_with(channel="C1")

            left = await box.execute(
                "manage_channel", {"action": "leave", "channel": "C1", "as": "bot"}, ctx
            )
            assert "left <#C1>" in left
            client.conversations_leave.assert_called_once_with(channel="C1")

            listed = await box.execute("manage_channel", {"action": "list"}, ctx)
            assert "dev" in listed

            topic = await box.execute(
                "manage_channel",
                {"action": "set_topic", "channel": "C1", "topic": "ship it"},
                ctx,
            )
            assert "set topic" in topic
            client.conversations_setTopic.assert_called_once_with(
                channel="C1", topic="ship it"
            )

            purpose = await box.execute(
                "manage_channel",
                {"action": "set_purpose", "channel": "C1", "purpose": "build log"},
                ctx,
            )
            assert "set purpose" in purpose

            box._find_user = AsyncMock(return_value={"id": "U2"})
            invited = await box.execute(
                "manage_channel",
                {"action": "invite", "channel": "C1", "user": "maaren"},
                ctx,
            )
            assert "invited <@U2>" in invited
            client.conversations_invite.assert_called_once_with(
                channel="C1", users="U2"
            )

            kicked = await box.execute(
                "manage_channel",
                {"action": "kick", "channel": "C1", "user": "maaren"},
                ctx,
            )
            assert "removed <@U2>" in kicked
            client.conversations_kick.assert_called_once_with(
                channel="C1", user="U2"
            )

            pinned = await box.execute(
                "manage_channel",
                {"action": "pin", "channel": "C1", "timestamp": "10.0"},
                ctx,
            )
            assert "pinned message 10.0" in pinned
            client.pins_add.assert_called_once_with(channel="C1", timestamp="10.0")

        created = await box.execute(
            "manage_channel", {"action": "create", "channel": "New Room"}, ctx
        )
        assert "new-room" in created
        client.conversations_create.assert_called_once_with(
            name="new-room", is_private=False
        )

        denied = await box.execute(
            "manage_channel",
            {"action": "join", "channel": "C1"},
            _ctx(client=client, is_owner=False, is_admin=False),
        )
        assert "owner/admin" in denied

    asyncio.run(run())


def test_manage_channel_invite_joins_public_channel_first():
    box = Toolbox(MagicMock())

    async def run():
        client = AsyncMock()
        client.conversations_join = AsyncMock(return_value={"ok": True})
        client.conversations_invite = AsyncMock(return_value={"ok": True})
        ctx = _ctx(client=client, is_dm=False)
        box._find_user = AsyncMock(return_value={"id": "U2"})
        info = {
            "id": "C1",
            "name": "dev",
            "is_member": False,
            "is_private": False,
        }
        with patch("bot.ai.tools.channel_info", AsyncMock(return_value=info)):
            invited = await box.execute(
                "manage_channel",
                {"action": "invite", "channel": "C1", "user": "maaren"},
                ctx,
            )
        assert "invited <@U2>" in invited
        client.conversations_join.assert_awaited_once_with(channel="C1")
        client.conversations_invite.assert_awaited_once_with(
            channel="C1", users="U2"
        )

    asyncio.run(run())


def test_manage_channel_refuses_unjoined_private_channel():
    box = Toolbox(MagicMock())

    async def run():
        client = AsyncMock()
        ctx = _ctx(client=client, is_dm=False)
        box._find_user = AsyncMock(return_value={"id": "U2"})
        info = {
            "id": "G1",
            "name": "secret",
            "is_member": False,
            "is_private": True,
        }
        with patch("bot.ai.tools.channel_info", AsyncMock(return_value=info)):
            result = await box.execute(
                "manage_channel",
                {"action": "invite", "channel": "G1", "user": "maaren"},
                ctx,
            )
        assert "private channel" in result
        client.conversations_join.assert_not_awaited()
        client.conversations_invite.assert_not_awaited()

    asyncio.run(run())


def test_manage_channel_kick_as_boi_uses_user_client():
    box = Toolbox(MagicMock())

    async def run():
        bot_client = AsyncMock()
        user_client = AsyncMock()
        user_client.conversations_kick = AsyncMock(return_value={"ok": True})
        ctx = _ctx(
            client=bot_client,
            bot_client=bot_client,
            user_client=user_client,
            is_dm=False,
        )
        box._find_user = AsyncMock(return_value={"id": "U2"})
        info = {"id": "C1", "name": "dev", "is_member": True}
        with patch("bot.ai.tools.channel_info", AsyncMock(return_value=info)):
            result = await box.execute(
                "manage_channel",
                {
                    "action": "kick",
                    "channel": "C1",
                    "user": "maaren",
                    "as": "boi",
                },
                ctx,
            )
        assert "removed <@U2>" in result
        user_client.conversations_kick.assert_awaited_once_with(
            channel="C1", user="U2"
        )
        bot_client.conversations_kick.assert_not_awaited()

    asyncio.run(run())


def test_api_request_uses_stored_token_and_guards_paths():
    from bot.api_keys import save_api_token

    class FakeResponse:
        status_code = 200
        is_success = True
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class FakeStream:
        status_code = 200
        is_success = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aiter_bytes(self):
            yield b'{"ok": true}'

    class FakeClient:
        calls: ClassVar[list[dict]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, **kwargs):
            FakeClient.calls.append({"method": method, "url": url, **kwargs})
            return FakeResponse()

        def stream(self, method, url, **kwargs):
            FakeClient.calls.append({"method": method, "url": url, **kwargs})
            return FakeStream()

    box = Toolbox(MagicMock())
    db = MagicMock()
    db.kv_get.return_value = "vercel-token"

    async def run():
        ctx = _ctx(db=db)
        with patch("bot.ai.tools.httpx.AsyncClient", return_value=FakeClient()):
            result = await box.execute(
                "api_request",
                {"service": "vercel", "method": "GET", "path": "/v6/deployments"},
                ctx,
            )
        assert '"status": 200' in result
        assert FakeClient.calls[0]["url"] == "https://api.vercel.com/v6/deployments"
        assert FakeClient.calls[0]["headers"]["Authorization"] == "Bearer vercel-token"

        bad_path = await box.execute(
            "api_request",
            {"service": "vercel", "path": "https://evil.example/steal"},
            ctx,
        )
        assert "relative API path" in bad_path

        channel_ctx = _ctx(db=db, is_dm=False)
        denied = await box.execute(
            "api_request", {"service": "vercel", "path": "/v6/deployments"}, channel_ctx
        )
        assert "direct messages" in denied

        # Storage round trip: db values are used when no env token is present.
        save_api_token(db, "vercel", "new-token")
        db.kv_set.assert_any_call("config:api_token:vercel", "new-token")

    asyncio.run(run())


def test_toolbox_hides_unconnected_integrations():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from bot.ai.tools import Toolbox

    settings = SimpleNamespace(
        browser_enabled=False,
        imagine_model=None,
        slack_user_token=None,
        slack_web_token=None,
        github_token="",
        github_username="",
        repo_url="",
        google_client_id="",
        google_client_secret="",
        google_refresh_token="",
        google_access_token="",
        imap_host="",
        imap_user="",
        imap_password="",
        mac_bridge_url="",
        mac_bridge_token="",
    )
    db = MagicMock()
    db.kv_get.return_value = ""
    with patch("bot.ai.tools.sys.platform", "linux"), \
         patch("bot.ai.tools.api_key_status", return_value={}):
        names = {
            tool["function"]["name"]
            for tool in Toolbox(settings, db).definitions
        }
    for hidden in (
        "browser",
        "github_write",
        "gmail",
        "google_calendar",
        "google_drive",
        "check_emails",
        "mac_control",
        "slack_status",
        "slack_dnd",
        "slack_activity",
        "api_request",
        "generate_image",
    ):
        assert hidden not in names
    for present in ("github_info", "sandbox", "post_message", "send_dm"):
        assert present in names


def test_memory_command_status():
    from bot.features.commands import cmd_memory
    from bot.runtime import runtime

    old_agent, old_settings, old_db = runtime.agent, runtime.settings, runtime.db
    runtime.agent = MagicMock()
    runtime.agent.memory = MagicMock()
    runtime.agent.memory.enabled = True
    runtime.agent.memory.model = "fake-embed"
    runtime.db = MagicMock()
    runtime.db.count_memory_vectors.return_value = 7
    runtime.settings = MagicMock()
    runtime.settings.is_admin.return_value = True

    async def run():
        with patch("bot.features.commands._say", AsyncMock()) as mock_say:
            await cmd_memory(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "status"},
                AsyncMock(),
            )
        text = mock_say.call_args[0][2]
        assert "semantic memory" in text
        assert "7" in text
        assert "fake-embed" in text

    try:
        asyncio.run(run())
    finally:
        runtime.agent, runtime.settings, runtime.db = old_agent, old_settings, old_db


def test_doctor_rejects_non_admins():
    from bot.features.doctor import cmd_doctor
    from bot.runtime import runtime

    old_settings = runtime.settings
    runtime.settings = MagicMock()
    runtime.settings.is_admin.return_value = False
    client = AsyncMock()

    async def run():
        with patch("bot.features.doctor.post_ephemeral", AsyncMock()) as mock_post:
            await cmd_doctor(AsyncMock(), {"channel_id": "C1", "user_id": "U1"}, client)
        assert "admin only" in mock_post.call_args[0][3]

    try:
        asyncio.run(run())
    finally:
        runtime.settings = old_settings


def test_lookup_user_includes_avatar_link():
    box = Toolbox(MagicMock())
    user = {
        "id": "U12345678",
        "name": "maaren",
        "real_name": "Maaren",
        "profile": {
            "display_name": "maaren",
            "image_192": "https://avatars.slack-edge.com/abc-192.png",
        },
    }
    with patch("bot.ai.tools.user_info", new=AsyncMock(return_value=user)):
        out = asyncio.run(
            box.execute("lookup_user", {"query": "U12345678"}, _ctx())
        )
    assert "avatars.slack-edge.com/abc-192.png" in out


def test_fetch_user_avatar_posts_the_picture():
    box = Toolbox(MagicMock())
    user = {
        "id": "U12345678",
        "name": "maaren",
        "profile": {
            "display_name": "maaren",
            "image_192": "https://avatars.slack-edge.com/abc-192.png",
            "image_512": "https://avatars.slack-edge.com/abc-512.png",
        },
    }
    ctx = _ctx(message_ts="1796490824.524679")
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 24
    with patch("bot.ai.tools.user_info", new=AsyncMock(return_value=user)), patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, png, {})),
    ):
        out = asyncio.run(
            box.execute("fetch_user_avatar", {"query": "<@U12345678>"}, ctx)
        )
    assert "posted" in out
    assert "[NO_REPLY]" in out
    upload = ctx.client.files_upload_v2.await_args.kwargs
    assert upload["channel"] == "C_HERE"
    assert upload["file"] == png
    assert upload["filename"] == "U12345678-pfp.png"
    assert "<@U12345678>" in upload["initial_comment"]
    ctx.client.reactions_add.assert_awaited_once_with(
        channel="C_HERE",
        timestamp="1796490824.524679",
        name="white_check_mark",
    )


def test_fetch_user_avatar_requires_an_unambiguous_user():
    box = Toolbox(MagicMock())
    users = [
        {"id": "U12345678", "name": "sam", "profile": {"display_name": "sam"}},
        {"id": "U87654321", "name": "samuel", "profile": {"display_name": "sam"}},
    ]
    with patch("bot.ai.tools.all_users", new=AsyncMock(return_value=users)):
        out = asyncio.run(
            box.execute("fetch_user_avatar", {"query": "sam"}, _ctx())
        )
    assert "multiple users" in out


def test_fetch_user_avatar_is_owner_admin_only():
    box = Toolbox(MagicMock())
    guest = {item["function"]["name"] for item in box.definitions_for(is_owner=False)}
    assert "fetch_user_avatar" not in guest
    out = asyncio.run(
        box.execute(
            "fetch_user_avatar",
            {"query": "me"},
            _ctx(is_owner=False, is_admin=False),
        )
    )
    assert "only the owner" in out


def test_owner_posting_checks_granted_customize_scope():
    from bot import slack_api

    class FakeResponse(dict):
        def __init__(self, data, headers):
            super().__init__(data)
            self.headers = headers

    class FakeClient:
        token = "xoxb-scope-test"

        async def auth_test(self):
            return FakeResponse(
                {"ok": True, "bot_id": "B1"},
                {"x-oauth-scopes": "chat:write,users:read"},
            )

        async def bots_info(self, bot):
            return {"bot": {"app_id": "A123"}}

        async def chat_postMessage(self, **kwargs):
            raise AssertionError("should not post when the scope is missing")

    slack_api._scope_cache.clear()
    slack_api._app_id_cache.clear()
    box = Toolbox(MagicMock())
    ctx = _ctx(client=FakeClient(), bot_client=FakeClient())

    async def run():
        result = await box.execute(
            "post_message",
            {"channel": "C1", "text": "hello", "as_user": True},
            ctx,
        )
        assert "chat:write.customize" in result
        assert "reinstall" in result
        assert "A123" in result

    asyncio.run(run())
