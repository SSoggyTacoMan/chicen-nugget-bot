import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import control
from bot.runtime import runtime


def test_control_channel_id_prefers_db_and_honours_off(tmp_path):
    db = Database(str(tmp_path / "control.db"))
    db.init()
    try:
        settings = SimpleNamespace(control_channel_id="C_ENV")
        assert control.control_channel_id(db, settings) == "C_ENV"
        db.kv_set(control.CONTROL_KEY, "C_DB")
        assert control.control_channel_id(db, settings) == "C_DB"
        assert control.is_control_channel("C_DB", db, settings)
        assert not control.is_control_channel("C_ENV", db, settings)
        db.kv_set(control.CONTROL_KEY, "off")
        assert control.control_channel_id(db, settings) == ""
        assert (
            control.control_channel_id(
                db, SimpleNamespace(control_channel_id="off")
            )
            == ""
        )
    finally:
        db.close()


def test_control_create_makes_a_private_room_with_the_owner_and_boi(tmp_path):
    db = Database(str(tmp_path / "control_create.db"))
    db.init()
    client = AsyncMock()
    client.conversations_create = AsyncMock(
        return_value={"channel": {"id": "C_CTRL", "name": "nugget-control"}}
    )
    old = (runtime.db, runtime.settings, runtime.user_id, runtime.client)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        boi_name="Chicen Nugget Boi",
    )
    runtime.user_id = "U_BOI"
    runtime.client = client
    command = {"user_id": "U_OWNER", "channel_id": "D1", "text": "create"}
    try:
        with patch("bot.features.control.post_as_boi", AsyncMock()) as welcome, patch(
            "bot.features.control.post_ephemeral", AsyncMock()
        ):
            asyncio.run(control.cmd_control(AsyncMock(), command, client))

        client.conversations_create.assert_awaited_once_with(
            name="nugget-control", is_private=True
        )
        assert client.conversations_invite.await_count == 2
        assert client.conversations_invite.await_args_list[0].kwargs == {
            "channel": "C_CTRL",
            "users": "U_OWNER",
        }
        assert client.conversations_invite.await_args_list[1].kwargs == {
            "channel": "C_CTRL",
            "users": "U_BOI",
        }
        client.conversations_setTopic.assert_awaited_once()
        welcome.assert_awaited_once()
        assert db.kv_get(control.CONTROL_KEY) == "C_CTRL"
    finally:
        runtime.db, runtime.settings, runtime.user_id, runtime.client = old
        db.close()


def test_control_off_clears_the_env_fallback(tmp_path):
    db = Database(str(tmp_path / "control_off.db"))
    db.init()
    client = AsyncMock()
    old = (runtime.db, runtime.settings)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", control_channel_id="C_ENV", boi_name="Boi"
    )
    command = {"user_id": "U_OWNER", "channel_id": "D1", "text": "off"}
    try:
        db.kv_set(control.CONTROL_KEY, "C_CTRL")
        with patch("bot.features.control.post_ephemeral", AsyncMock()):
            asyncio.run(control.cmd_control(AsyncMock(), command, client))
        assert control.control_channel_id(db, runtime.settings) == ""
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_control_is_owner_only(tmp_path):
    db = Database(str(tmp_path / "control_owner.db"))
    db.init()
    client = AsyncMock()
    old = (runtime.db, runtime.settings)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", control_channel_id="", boi_name="Boi"
    )
    command = {"user_id": "U_GUEST", "channel_id": "D1", "text": "create"}
    try:
        with patch("bot.features.control.post_ephemeral", AsyncMock()) as say:
            asyncio.run(control.cmd_control(AsyncMock(), command, client))
        assert "only the owner" in say.await_args.args[3]
        client.conversations_create.assert_not_awaited()
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_on_message_routes_the_control_channel_to_the_control_handler(tmp_path):
    from bot.features.agent import on_message

    db = Database(str(tmp_path / "control_route.db"))
    db.init()
    db.kv_set(control.CONTROL_KEY, "C_CTRL")
    old = (runtime.db, runtime.settings, runtime.agent, runtime.bot_user_id, runtime.user_id)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        boi_name="Boi",
        ai_enabled=True,
        is_admin=lambda _user: False,
    )
    runtime.agent = object()
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    try:
        with patch(
            "bot.features.agent._handle_control_message", AsyncMock()
        ) as handler:
            asyncio.run(
                on_message(
                    {
                        "channel": "C_CTRL",
                        "channel_type": "group",
                        "user": "U_OWNER",
                        "text": "hello",
                        "ts": "1.0",
                    },
                    AsyncMock(),
                )
            )
        handler.assert_awaited_once()
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_control_message_uses_a_dm_like_turn_and_delivers_as_boi(tmp_path):
    from bot.features.agent import _handle_control_message

    db = Database(str(tmp_path / "control_turn.db"))
    db.init()
    client = AsyncMock()
    agent = AsyncMock()
    agent.reply = AsyncMock(return_value="control reply")
    old = (runtime.db, runtime.settings, runtime.agent, runtime.client, runtime.user_id)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        ai_enabled=True,
        ai_allow_admins=False,
        slack_bot_token="xoxb-test",
        slack_user_cookie=None,
    )
    runtime.agent = agent
    runtime.client = client
    runtime.user_id = "U_BOI"
    event = {
        "channel": "C_CTRL",
        "channel_type": "group",
        "user": "U_OWNER",
        "text": "hello",
        "ts": "1.0",
    }
    try:
        with patch("bot.features.agent.fetch_slack_images", AsyncMock(return_value=[])), patch(
            "bot.features.agent.transcribe_slack_audio", AsyncMock(return_value=[])
        ), patch(
            "bot.features.agent._post_chunks", AsyncMock(return_value=["1.1"])
        ) as send, patch(
            "bot.features.agent.record_answer"
        ):
            asyncio.run(_handle_control_message(event, client))

        kwargs = agent.reply.call_args.kwargs
        assert kwargs["is_dm"] is True
        assert kwargs["trigger"] == "dm"
        assert kwargs["public_veto"] is False
        assert kwargs["safety_review"] is False
        send.assert_awaited_once()
        assert send.await_args.args[1] == "C_CTRL"
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.client, runtime.user_id = old
        db.close()


def _run_control(tmp_path, event):
    from bot.features.agent import _handle_control_message

    db = Database(str(tmp_path / "control_thread.db"))
    db.init()
    client = AsyncMock()
    agent = AsyncMock()
    agent.reply = AsyncMock(return_value="control reply")
    old = (runtime.db, runtime.settings, runtime.agent, runtime.client, runtime.user_id)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        ai_enabled=True,
        ai_allow_admins=False,
        slack_bot_token="xoxb-test",
        slack_user_cookie=None,
    )
    runtime.agent = agent
    runtime.client = client
    runtime.user_id = "U_BOI"
    try:
        with patch("bot.features.agent.fetch_slack_images", AsyncMock(return_value=[])), patch(
            "bot.features.agent.transcribe_slack_audio", AsyncMock(return_value=[])
        ), patch(
            "bot.features.agent._post_chunks", AsyncMock(return_value=["1.1"])
        ) as send, patch("bot.features.agent.record_answer"):
            asyncio.run(_handle_control_message(event, client))
        return agent, send
    finally:
        runtime.db, runtime.settings, runtime.agent, runtime.client, runtime.user_id = old
        db.close()


def test_control_top_level_message_is_answered_in_a_thread(tmp_path):
    event = {
        "channel": "C_CTRL",
        "channel_type": "group",
        "user": "U_OWNER",
        "text": "hello",
        "ts": "5.0",
    }
    agent, send = _run_control(tmp_path, event)
    assert agent.reply.call_args.kwargs["thread_ts"] == "5.0"
    assert send.await_args.kwargs["thread_ts"] == "5.0"


def test_control_thread_message_stays_in_its_thread(tmp_path):
    event = {
        "channel": "C_CTRL",
        "channel_type": "group",
        "user": "U_OWNER",
        "text": "and this?",
        "ts": "6.0",
        "thread_ts": "5.0",
    }
    agent, send = _run_control(tmp_path, event)
    assert send.await_args.kwargs["thread_ts"] == "5.0"


def test_control_file_only_message_is_not_dropped(tmp_path):
    event = {
        "channel": "C_CTRL",
        "channel_type": "group",
        "user": "U_OWNER",
        "text": "",
        "ts": "7.0",
        "thread_ts": "5.0",
        "files": [
            {"id": "F1", "name": "slick.pdf", "mimetype": "application/pdf", "filetype": "pdf"}
        ],
    }
    agent, send = _run_control(tmp_path, event)
    sent_text = agent.reply.call_args.kwargs["text"]
    assert "slick.pdf" in sent_text
    send.assert_awaited_once()


def test_adopt_existing_control_channel_with_both_bots(tmp_path):
    db = Database(str(tmp_path / "control_adopt.db"))
    db.init()
    client = AsyncMock()
    client.conversations_list = AsyncMock(
        return_value={
            "channels": [
                {
                    "id": "C_CTRL",
                    "name": "agentic-helpers",
                    "is_private": True,
                    "is_member": True,
                }
            ]
        }
    )
    client.conversations_members = AsyncMock(
        return_value={"members": ["U_OWNER", "U_BOT", "U_BOI"]}
    )
    old = (runtime.bot_user_id, runtime.user_id)
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    try:
        adopted = asyncio.run(
            control.adopt_existing_control_channel(client, db, settings)
        )
        assert adopted == "C_CTRL"
        assert db.kv_get(control.CONTROL_KEY) == "C_CTRL"
    finally:
        runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_adopt_skips_a_channel_missing_an_account(tmp_path):
    db = Database(str(tmp_path / "control_adopt_missing.db"))
    db.init()
    client = AsyncMock()
    client.conversations_list = AsyncMock(
        return_value={
            "channels": [
                {
                    "id": "C_CTRL",
                    "name": "agentic-helpers",
                    "is_private": True,
                    "is_member": True,
                }
            ]
        }
    )
    client.conversations_members = AsyncMock(
        return_value={"members": ["U_OWNER", "U_BOT"]}
    )
    old = (runtime.bot_user_id, runtime.user_id)
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    try:
        adopted = asyncio.run(
            control.adopt_existing_control_channel(client, db, settings)
        )
        assert adopted == ""
        assert db.kv_get(control.CONTROL_KEY) is None
    finally:
        runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_adopt_respects_an_explicit_off(tmp_path):
    db = Database(str(tmp_path / "control_adopt_off.db"))
    db.init()
    db.kv_set(control.CONTROL_KEY, "off")
    client = AsyncMock()
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    old = (runtime.bot_user_id, runtime.user_id)
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    try:
        adopted = asyncio.run(
            control.adopt_existing_control_channel(client, db, settings)
        )
        assert adopted == ""
        client.conversations_members.assert_not_awaited()
    finally:
        runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_adopt_retries_a_rate_limited_channel_list(tmp_path):
    db = Database(str(tmp_path / "control_adopt_retry.db"))
    db.init()
    client = AsyncMock()
    client.conversations_list = AsyncMock(
        side_effect=[
            RuntimeError("ratelimited"),
            {
                "channels": [
                    {
                        "id": "C_CTRL",
                        "name": "agentic-helpers",
                        "is_private": True,
                        "is_member": True,
                    }
                ]
            },
        ]
    )
    client.conversations_members = AsyncMock(
        return_value={"members": ["U_OWNER", "U_BOT", "U_BOI"]}
    )
    old = (runtime.bot_user_id, runtime.user_id)
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    try:
        with patch("bot.features.control.asyncio.sleep", AsyncMock()):
            adopted = asyncio.run(
                control.adopt_existing_control_channel(client, db, settings)
            )
        assert adopted == "C_CTRL"
        assert client.conversations_list.await_count == 2
    finally:
        runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_control_channel_name_can_disable_adoption(tmp_path):
    db = Database(str(tmp_path / "control_name.db"))
    db.init()
    try:
        assert control.control_channel_name(
            db, SimpleNamespace(control_channel_name="none")
        ) == ""
        assert control.control_channel_name(
            db, SimpleNamespace(control_channel_name="agentic-helpers")
        ) == "agentic-helpers"
    finally:
        db.close()


def test_adopt_retries_a_rate_limited_member_list(tmp_path):
    db = Database(str(tmp_path / "control_adopt_members_retry.db"))
    db.init()
    client = AsyncMock()
    client.conversations_list = AsyncMock(
        return_value={
            "channels": [
                {
                    "id": "C_CTRL",
                    "name": "agentic-helpers",
                    "is_private": True,
                    "is_member": True,
                }
            ]
        }
    )
    client.conversations_members = AsyncMock(
        side_effect=[
            RuntimeError("ratelimited"),
            {"members": ["U_OWNER", "U_BOT", "U_BOI"]},
        ]
    )
    old = (runtime.bot_user_id, runtime.user_id)
    runtime.bot_user_id = "U_BOT"
    runtime.user_id = "U_BOI"
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    try:
        with patch("bot.features.control.asyncio.sleep", AsyncMock()):
            adopted = asyncio.run(
                control.adopt_existing_control_channel(client, db, settings)
            )
        assert adopted == "C_CTRL"
        assert client.conversations_members.await_count == 2
    finally:
        runtime.bot_user_id, runtime.user_id = old
        db.close()


def test_forget_targets_the_control_conversation(tmp_path):
    from bot.features.ai_commands import _channel_thread_keys

    db = Database(str(tmp_path / "control_forget.db"))
    db.init()
    db.kv_set(control.CONTROL_KEY, "C_CTRL")
    old = (runtime.db, runtime.settings)
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        control_channel_id="",
        control_channel_name="agentic-helpers",
    )
    try:
        assert _channel_thread_keys("C_CTRL", "") == ["control:C_CTRL"]
        assert _channel_thread_keys("C_OTHER", "") == []
    finally:
        runtime.db, runtime.settings = old
        db.close()
