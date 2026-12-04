import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import access
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "access.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    moderators = {"U_ADMIN", "U_MOD", "U_OWNER"}
    values = {
        "access_channel_id": "C_PRIVATE",
        "admin_channel_id": None,
        "owner_user_id": "U_OWNER",
        "access_panel_channel_id": "C_PANEL",
        "watched_channel_ids": {"C_WATCH"},
        "access_panel_text": "request access here",
        "access_cooldown_hours": 24,
        "access_auto_approve": False,
        "admin_user_ids": {"U_ADMIN"},
        "moderator_user_ids": {"U_MOD"},
        "logs_channel_id": None,
        "can_moderate": lambda user: user in moderators,
        "is_admin": lambda user: user in moderators,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _body(user="U_ADMIN", request_id=None, channel="C_ADMIN", ts="1.1"):
    body = {
        "user": {"id": user},
        "container": {"channel_id": channel, "message_ts": ts},
        "channel": {"id": channel},
        "message": {"ts": ts},
        "trigger_id": "trigger",
    }
    if request_id is not None:
        body["actions"] = [{"value": str(request_id)}]
    return body


def test_access_enabled_honors_the_tier2_override_and_channel(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(access_channel_id=None)
    try:
        assert access.access_enabled() is False
        db.kv_set("config:access_channel_id", "C_OVERRIDE")
        assert access.access_channel_id() == "C_OVERRIDE"
        assert access.access_enabled() is True
        db.kv_set("config:tier2", "false")
        assert access.access_enabled() is False
    finally:
        runtime.db, runtime.settings = old


def test_admin_channel_override_understands_dm_and_real_channels(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(admin_channel_id="C_FALLBACK")
    try:
        assert access.admin_channel_id() == "C_FALLBACK"
        for value in ("dm", "DMS", "none", ""):
            db.kv_set("config:admin_channel_id", value)
            assert access.admin_channel_id() is None
        db.kv_set("config:admin_channel_id", "C_REVIEW")
        assert access.admin_channel_id() == "C_REVIEW"
    finally:
        runtime.db, runtime.settings = old


def test_ensure_panel_creates_and_updates_the_panel(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value={"ts": "1.1"})
        update = AsyncMock(return_value=True)
        monkeypatch.setattr(access, "post", post)
        monkeypatch.setattr(access, "update", update)

        assert asyncio.run(access.ensure_panel(SimpleNamespace())) == "1.1"
        assert post.await_count == 1
        assert db.kv_get(access.PANEL_KV.format("C_PANEL")) == "1.1"

        post.reset_mock()
        assert asyncio.run(access.ensure_panel(SimpleNamespace())) == "1.1"
        assert update.await_count == 1
        assert post.await_count == 0

        update.return_value = False
        post.return_value = {"ts": "2.2"}
        assert asyncio.run(access.ensure_panel(SimpleNamespace())) == "2.2"
        assert post.await_count == 1
    finally:
        runtime.db, runtime.settings = old


def test_ensure_panel_uses_a_watched_channel_and_can_fail(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(access_panel_channel_id=None)
    try:
        post = AsyncMock(return_value={"ts": "1.1"})
        monkeypatch.setattr(access, "post", post)
        assert asyncio.run(access.ensure_panel(SimpleNamespace())) == "1.1"
        assert post.await_args.args[1] == "C_WATCH"

        post.return_value = None
        db.kv_del(access.PANEL_KV.format("C_WATCH"))
        assert asyncio.run(access.ensure_panel(SimpleNamespace())) is None
    finally:
        runtime.db, runtime.settings = old


def test_ensure_panel_is_off_when_access_is_disabled(tmp_path):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:tier2", "false")
        assert asyncio.run(access.ensure_panel(SimpleNamespace())) is None
    finally:
        runtime.db, runtime.settings = old


def test_request_submit_rejects_banned_disabled_and_unagreed_users(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock()
        monkeypatch.setattr(access, "post", post)
        client = SimpleNamespace()
        view = {"state": {"values": {"agree": {"value": {"selected_options": [{"value": "yes"}]}}}}}

        db.add_ban("U_BANNED")
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U_BANNED"}}, view, client
            )
        )
        assert "can't request access" in post.await_args.args[2]

        runtime.settings = _settings(access_channel_id=None)
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U1"}}, view, client
            )
        )
        assert "isn't set up" in post.await_args.args[2]

        runtime.settings = _settings()
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(),
                {"user": {"id": "U1"}},
                {"state": {"values": {}}},
                client,
            )
        )
        assert "agree to the house rules" in post.await_args.args[2]
    finally:
        runtime.db, runtime.settings = old


def test_request_submit_handles_membership_pending_and_cooldown(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock()
        monkeypatch.setattr(access, "post", post)
        client = SimpleNamespace()
        agreed = {
            "state": {
                "values": {
                    "agree": {"value": {"selected_options": [{"value": "yes"}]}},
                    "reason": {"value": {"value": "because"}},
                }
            }
        }

        member = AsyncMock(return_value=True)
        monkeypatch.setattr(access, "is_channel_member", member)
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U1"}}, agreed, client
            )
        )
        assert "already a member" in post.await_args.args[2]

        member.return_value = False
        request_id = db.create_access_request("U1", "first")
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U1"}}, agreed, client
            )
        )
        assert f"*#{request_id}* pending" in post.await_args.args[2]

        db.decide_access(request_id, "denied", "U_ADMIN")
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U1"}}, agreed, client
            )
        )
        assert "asked recently" in post.await_args.args[2]
    finally:
        runtime.db, runtime.settings = old


def test_request_submit_auto_approves_or_forwards_to_admins(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(access_auto_approve=True)
    try:
        post = AsyncMock()
        ephemeral = AsyncMock()
        monkeypatch.setattr(access, "post", post)
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        notify = AsyncMock()
        log = AsyncMock()
        monkeypatch.setattr(access, "_notify_admins", notify)
        monkeypatch.setattr(access, "_log", log)
        monkeypatch.setattr(access, "is_channel_member", AsyncMock(return_value=False))
        client = SimpleNamespace()
        view = {
            "state": {
                "values": {
                    "agree": {"value": {"selected_options": [{"value": "yes"}]}},
                    "reason": {"value": {"value": "please"}},
                }
            }
        }

        invite = AsyncMock(return_value=(True, ""))
        monkeypatch.setattr(access, "invite_to_channel", invite)
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U1"}}, view, client
            )
        )
        row = db.pending_access_for_user("U1")
        assert row is None
        latest = db._one("SELECT * FROM access_requests ORDER BY id DESC LIMIT 1")
        assert latest["status"] == "approved"
        assert "you're in" in post.await_args.args[2]
        notify.assert_not_awaited()
        log.assert_awaited_once()

        invite.return_value = (False, "not_in_channel")
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U2"}}, view, client
            )
        )
        row = db.pending_access_for_user("U2")
        assert row is not None
        assert "auto-invite failed" in post.await_args.args[2]
        assert notify.await_count == 1

        runtime.settings = _settings(access_auto_approve=False)
        post.reset_mock()
        asyncio.run(
            access.on_request_submit(
                AsyncMock(), {"user": {"id": "U3"}}, view, client
            )
        )
        assert "sent" in post.await_args.args[2]
        assert db.pending_access_for_user("U3") is not None
        assert notify.await_count == 2
    finally:
        runtime.db, runtime.settings = old


def test_approve_rejects_non_moderators_missing_and_already_decided(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        update = AsyncMock()
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        monkeypatch.setattr(access, "update", update)
        client = SimpleNamespace()

        asyncio.run(access.on_approve(AsyncMock(), _body("U1", 1), client))
        assert "only moderators" in ephemeral.await_args.args[3]

        asyncio.run(access.on_approve(AsyncMock(), _body("U_ADMIN", 999), client))
        assert "no longer exists" in ephemeral.await_args.args[3]

        request_id = db.create_access_request("U1", "please")
        db.decide_access(request_id, "denied", "U_ADMIN")
        asyncio.run(
            access.on_approve(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        assert "already denied" in ephemeral.await_args.args[3]
        assert update.await_count == 1
    finally:
        runtime.db, runtime.settings = old


def test_approve_blocks_self_approval_and_banned_users(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        client = SimpleNamespace()

        request_id = db.create_access_request("U_MOD", "self")
        asyncio.run(
            access.on_approve(AsyncMock(), _body("U_MOD", request_id), client)
        )
        assert "can't approve your own" in ephemeral.await_args.args[3]

        request_id = db.create_access_request("U_BANNED", "please")
        db.add_ban("U_BANNED")
        asyncio.run(
            access.on_approve(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        assert "banned" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_approve_reports_invite_failures_and_approves_on_success(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        post = AsyncMock()
        update = AsyncMock()
        log = AsyncMock()
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        monkeypatch.setattr(access, "post", post)
        monkeypatch.setattr(access, "update", update)
        monkeypatch.setattr(access, "_log", log)
        client = SimpleNamespace()
        request_id = db.create_access_request("U1", "please")

        invite = AsyncMock(return_value=(False, "missing_scope"))
        monkeypatch.setattr(access, "invite_to_channel", invite)
        asyncio.run(
            access.on_approve(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        assert "missing_scope" in ephemeral.await_args.args[3]
        assert "groups:write" in ephemeral.await_args.args[3]
        assert db.access_request(request_id)["status"] == "pending"

        invite.return_value = (True, "")
        asyncio.run(
            access.on_approve(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        assert db.access_request(request_id)["status"] == "approved"
        assert update.await_count == 1
        assert "welcome to" in post.await_args.args[2]
        log.assert_awaited_once()
    finally:
        runtime.db, runtime.settings = old


def test_deny_opens_a_modal_with_the_request_metadata(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        client = SimpleNamespace(views_open=AsyncMock())
        request_id = db.create_access_request("U1", "please")

        asyncio.run(
            access.on_deny(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        view = client.views_open.await_args.kwargs["view"]
        assert view["callback_id"] == "access_deny_modal"
        metadata = json.loads(view["private_metadata"])
        assert metadata["id"] == request_id
        assert metadata["admin"] == "U_ADMIN"
        assert metadata["channel"] == "C_ADMIN"

        asyncio.run(access.on_deny(AsyncMock(), _body("U1", request_id), client))
        assert "only moderators" in ephemeral.await_args.args[3]

        client.views_open.side_effect = RuntimeError("expired")
        asyncio.run(
            access.on_deny(AsyncMock(), _body("U_ADMIN", request_id), client)
        )
        assert "couldn't open the deny dialog" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_deny_submit_uses_the_authenticated_actor_and_sends_the_note(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock()
        update = AsyncMock()
        log = AsyncMock()
        monkeypatch.setattr(access, "post", post)
        monkeypatch.setattr(access, "update", update)
        monkeypatch.setattr(access, "_log", log)
        client = SimpleNamespace()
        request_id = db.create_access_request("U1", "please")
        view = {
            "private_metadata": json.dumps(
                {
                    "id": request_id,
                    "channel": "C_ADMIN",
                    "ts": "1.1",
                    "admin": "U_FAKE_ADMIN",
                }
            ),
            "state": {"values": {"note": {"value": {"value": "not this time"}}}},
        }

        asyncio.run(
            access.on_deny_submit(
                AsyncMock(), {"user": {"id": "U1"}}, view, client
            )
        )
        assert db.access_request(request_id)["status"] == "pending"

        asyncio.run(
            access.on_deny_submit(
                AsyncMock(), {"user": {"id": "U_ADMIN"}}, view, client
            )
        )
        row = db.access_request(request_id)
        assert row["status"] == "denied"
        assert row["decided_by"] == "U_ADMIN"
        assert "not this time" in row["admin_note"]
        assert update.await_count == 1
        assert "wasn't approved" in post.await_args.args[2]
        assert "not this time" in post.await_args.args[2]
        log.assert_awaited_once()

        asyncio.run(
            access.on_deny_submit(
                AsyncMock(),
                {"user": {"id": "U_ADMIN"}},
                {"private_metadata": "not json"},
                client,
            )
        )
    finally:
        runtime.db, runtime.settings = old


def test_pending_and_accesspanel_are_moderator_only(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(access, "post_ephemeral", ephemeral)
        client = SimpleNamespace()

        asyncio.run(
            access.cmd_pending(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                client,
            )
        )
        assert "only moderators" in ephemeral.await_args.args[3]

        asyncio.run(
            access.cmd_pending(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                client,
            )
        )
        assert "no pending" in ephemeral.await_args.args[3]

        request_id = db.create_access_request("U2", "please")
        asyncio.run(
            access.cmd_pending(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                client,
            )
        )
        assert f"`#{request_id}`" in ephemeral.await_args.args[3]
        assert "the admin DM" in ephemeral.await_args.args[3]

        asyncio.run(
            access.cmd_accesspanel(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": ""},
                client,
            )
        )
        assert "only moderators" in ephemeral.await_args.args[3]

        monkeypatch.setattr(access, "ensure_panel", AsyncMock(return_value="1.1"))
        asyncio.run(
            access.cmd_accesspanel(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "<#C_PANEL>"},
                client,
            )
        )
        assert "access panel updated" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_first_channel_arg_and_action_value_helpers():
    assert access._first_channel_arg("<#C123|general>") == "C123"
    assert access._first_channel_arg("nothing") is None
    assert access._action_value({"actions": [{"value": "12"}]}) == 12
    assert access._action_value({"actions": [{"value": "x"}]}) is None
    assert access._action_value({}) is None
