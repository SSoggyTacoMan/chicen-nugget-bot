import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.features import threads
from bot.runtime import runtime


@pytest.fixture(autouse=True)
def _channels_allowed(request, monkeypatch):
    # Most tests here are about what the helpers say, not where; the channel
    # rules have their own tests below.
    if "channel_rules" not in request.node.name:
        monkeypatch.setattr(threads.channel_rules, "allowed", lambda *_args: True)


class FakeApp:
    def __init__(self):
        self.events = {}
        self.actions = {}

    def event(self, name):
        def register(fn):
            self.events[name] = fn
            return fn

        return register

    def action(self, name):
        def register(fn):
            self.actions[name] = fn
            return fn

        return register


def _settings(**overrides):
    values = {"usergroup_guard": True, "thread_helper": True}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_mention_and_thread_markers_are_recognized():
    assert threads.has_usergroup_mention("<@U1> <!subteam^S123|team> hi") is True
    assert threads.has_usergroup_mention("<!subteam^S123>") is True
    assert threads.has_usergroup_mention("<!here>") is False
    assert threads.has_usergroup_mention("") is False
    assert threads.wants_thread_anchor("reply :thread: here") is True
    assert threads.wants_thread_anchor("reply 🧵 here") is True
    assert threads.wants_thread_anchor("nothing") is False


def test_register_wires_message_and_buttons():
    app = FakeApp()
    threads.register(app)
    # handlers.on_message calls threads.on_message; Bolt runs one listener per event.
    assert "message" not in app.events
    assert app.actions["send_thread_msg"] is threads.on_send_thread_msg
    assert app.actions["dismiss_thread_msg"] is threads.on_dismiss_thread_msg


def test_on_message_ignores_disabled_features_bots_and_dms(monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    old_settings, old_bot = runtime.settings, runtime.bot_user_id
    try:
        runtime.settings = _settings(usergroup_guard=False, thread_helper=False)
        runtime.bot_user_id = "U_BOT"
        client = SimpleNamespace(conversations_history=AsyncMock())
        asyncio.run(threads.on_message({"user": "U1", "channel": "C1"}, client))
        assert post.await_count == 0

        runtime.settings = _settings()
        asyncio.run(
            threads.on_message(
                {"user": "U1", "channel": "C1", "bot_id": "B1"}, client
            )
        )
        asyncio.run(
            threads.on_message(
                {"user": "U1", "channel": "C1", "subtype": "bot_message"}, client
            )
        )
        asyncio.run(threads.on_message({"user": "U_BOT", "channel": "C1"}, client))
        asyncio.run(
            threads.on_message(
                {"user": "U1", "channel": "D1", "channel_type": "im"}, client
            )
        )
        assert post.await_count == 0
    finally:
        runtime.settings, runtime.bot_user_id = old_settings, old_bot


def test_usergroup_reply_guard_warns_only_when_the_parent_mentions_a_group(monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    old_settings, old_bot = runtime.settings, runtime.bot_user_id
    try:
        runtime.settings = _settings(usergroup_guard=True, thread_helper=False)
        runtime.bot_user_id = "U_BOT"
        client = SimpleNamespace(
            conversations_history=AsyncMock(
                return_value={"messages": [{"text": "<!subteam^S1|team> hello"}]}
            )
        )
        asyncio.run(
            threads.on_message(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "2.0",
                    "thread_ts": "1.0",
                },
                client,
            )
        )
        assert post.await_count == 1
        assert "pings the whole group" in post.await_args.args[2]

        post.reset_mock()
        client.conversations_history.return_value = {"messages": [{"text": "hi"}]}
        asyncio.run(
            threads.on_message(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "2.0",
                    "thread_ts": "1.0",
                },
                client,
            )
        )
        assert post.await_count == 0
    finally:
        runtime.settings, runtime.bot_user_id = old_settings, old_bot


def test_usergroup_reply_guard_respects_group_whitelist(tmp_path, monkeypatch):
    from bot.db import Database

    db = Database(str(tmp_path / "guard.db"))
    db.init()
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    old_settings, old_bot, old_db = runtime.settings, runtime.bot_user_id, runtime.db
    event = {
        "user": "U1",
        "channel": "C1",
        "channel_type": "channel",
        "ts": "2.0",
        "thread_ts": "1.0",
    }
    try:
        runtime.settings = _settings(usergroup_guard=True, thread_helper=False)
        runtime.bot_user_id = "U_BOT"
        runtime.db = db
        client = SimpleNamespace(
            conversations_history=AsyncMock(
                return_value={"messages": [{"text": "<!subteam^S2|other> hi"}]}
            )
        )

        asyncio.run(threads.on_message(event, client))
        assert post.await_count == 1

        post.reset_mock()
        db.kv_set("config:usergroup_guard_groups", "S1")
        asyncio.run(threads.on_message(event, client))
        assert post.await_count == 0

        client.conversations_history.return_value = {
            "messages": [
                {"text": "<!subteam^S2|other> <!subteam^S1|mine>"}
            ]
        }
        asyncio.run(threads.on_message(event, client))
        assert post.await_count == 1

        post.reset_mock()
        db.kv_set("config:usergroup_guard_groups", "")
        client.conversations_history.return_value = {
            "messages": [{"text": "<!subteam^S2|other> hi"}]
        }
        asyncio.run(threads.on_message(event, client))
        assert post.await_count == 1
    finally:
        runtime.settings, runtime.bot_user_id, runtime.db = (
            old_settings,
            old_bot,
            old_db,
        )
        db.close()


def test_parent_lookup_failure_is_ignored(monkeypatch):
    old_settings, old_bot = runtime.settings, runtime.bot_user_id
    try:
        runtime.settings = _settings(usergroup_guard=True, thread_helper=False)
        runtime.bot_user_id = "U_BOT"
        client = SimpleNamespace(
            conversations_history=AsyncMock(side_effect=RuntimeError("slack down"))
        )
        asyncio.run(
            threads.on_message(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "ts": "2.0",
                    "thread_ts": "1.0",
                },
                client,
            )
        )
        assert client.conversations_history.await_count == 1
    finally:
        runtime.settings, runtime.bot_user_id = old_settings, old_bot


def test_thread_helper_posts_an_anchor_or_offers_a_button(monkeypatch):
    post = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    monkeypatch.setattr(threads, "post_ephemeral", ephemeral)
    old_settings, old_bot = runtime.settings, runtime.bot_user_id
    try:
        runtime.settings = _settings(usergroup_guard=False, thread_helper=True)
        runtime.bot_user_id = "U_BOT"
        client = SimpleNamespace()

        asyncio.run(
            threads.on_message(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "text": "<!subteam^S1> :thread:",
                },
                client,
            )
        )
        assert post.await_args.args[2] == ":thread: thread here!"

        post.reset_mock()
        asyncio.run(
            threads.on_message(
                {
                    "user": "U1",
                    "channel": "C1",
                    "channel_type": "channel",
                    "text": "<!subteam^S1>",
                },
                client,
            )
        )
        assert post.await_count == 0
        assert ephemeral.await_count == 1
        assert ephemeral.await_args.kwargs["blocks"][1]["type"] == "actions"
    finally:
        runtime.settings, runtime.bot_user_id = old_settings, old_bot


def test_thread_message_buttons_ack_and_clean_up(monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    ack = AsyncMock()
    respond = AsyncMock()

    async def run():
        await threads.on_send_thread_msg(
            ack,
            {"channel": {"id": "C1"}},
            SimpleNamespace(),
            respond,
        )
        assert post.await_args.args[1:] == ("C1", ":thread: thread here!")
        respond.assert_awaited_once_with(delete_original=True)

        ack.reset_mock()
        respond.reset_mock()
        respond.side_effect = RuntimeError("gone")
        await threads.on_dismiss_thread_msg(ack, respond)
        ack.assert_awaited_once()
        respond.assert_awaited_once_with(delete_original=True)

    asyncio.run(run())


def test_send_thread_msg_falls_back_to_the_container_channel(monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    asyncio.run(
        threads.on_send_thread_msg(
            AsyncMock(),
            {"container": {"channel_id": "C2"}},
            SimpleNamespace(),
            AsyncMock(),
        )
    )
    assert post.await_args.args[1] == "C2"



def _rules_db(tmp_path):
    from bot.db import Database

    db = Database(tmp_path / "test.db")
    db.init()
    return db


def _rules_settings(ambient_channels=frozenset({"C_AMB"})):
    ns = _settings()
    ns.ai_gate_enabled = True
    ns.ai_ambient_channels = ambient_channels
    ns.ai_allowed = lambda channel: True
    return ns


def test_channel_rules_follow_whitelist_on_off_and_blocklist(tmp_path):
    from bot import channel_rules

    db = _rules_db(tmp_path)
    settings = _rules_settings()
    allowed = channel_rules.allowed
    # Default: follow the ambient whitelist.
    assert allowed(settings, db, "usergroup_guard", "C_AMB")
    assert not allowed(settings, db, "usergroup_guard", "C_OTHER")
    # Mixed: whitelist minus a blocked channel.
    db.kv_set("config:usergroup_guard_blocked", "C_AMB")
    assert not allowed(settings, db, "usergroup_guard", "C_AMB")
    # Blocklist alone: everywhere except.
    db.kv_set("config:usergroup_guard", "true")
    assert allowed(settings, db, "usergroup_guard", "C_OTHER")
    assert not allowed(settings, db, "usergroup_guard", "C_AMB")
    # Off wins, and settings are per feature.
    db.kv_set("config:usergroup_guard", "false")
    assert not allowed(settings, db, "usergroup_guard", "C_OTHER")
    assert allowed(settings, db, "thread_helper", "C_AMB")
    assert "every channel" not in channel_rules.describe(settings, db, "thread_helper")


def test_channel_rules_keep_guard_and_helper_quiet_outside_their_channels(tmp_path, monkeypatch):
    post = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    monkeypatch.setattr(threads, "post_ephemeral", ephemeral)
    old = (runtime.settings, runtime.bot_user_id, runtime.db)
    try:
        runtime.settings = _rules_settings()
        runtime.bot_user_id = "U_BOT"
        runtime.db = _rules_db(tmp_path)
        client = SimpleNamespace(
            conversations_history=AsyncMock(return_value={"messages": [{"text": "<!subteam^S1>"}]})
        )
        reply = {"user": "U1", "channel_type": "channel", "ts": "2.0", "thread_ts": "1.0"}
        ping = {"user": "U1", "channel_type": "channel", "ts": "3.0", "text": "<!subteam^S1> hi"}
        # Not on the ambient whitelist: nothing.
        asyncio.run(threads.on_message({**reply, "channel": "C_OTHER"}, client))
        asyncio.run(threads.on_message({**ping, "channel": "C_OTHER"}, client))
        assert post.await_count == 0 and ephemeral.await_count == 0
        # Whitelisted: both act.
        asyncio.run(threads.on_message({**reply, "channel": "C_AMB"}, client))
        asyncio.run(threads.on_message({**ping, "channel": "C_AMB"}, client))
        assert post.await_count == 1 and ephemeral.await_count == 1
        # The guard's own blocklist silences it but not the helper.
        runtime.db.kv_set("config:usergroup_guard_blocked", "C_AMB")
        asyncio.run(threads.on_message({**reply, "channel": "C_AMB"}, client))
        asyncio.run(threads.on_message({**ping, "channel": "C_AMB", "ts": "4.0"}, client))
        assert post.await_count == 1 and ephemeral.await_count == 2
    finally:
        runtime.settings, runtime.bot_user_id, runtime.db = old


def test_group_dms_are_never_touched(monkeypatch):
    post = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    monkeypatch.setattr(threads, "post_ephemeral", ephemeral)
    old = (runtime.settings, runtime.bot_user_id)
    try:
        runtime.settings = _settings()
        runtime.bot_user_id = "U_BOT"
        client = SimpleNamespace(
            conversations_history=AsyncMock(return_value={"messages": [{"text": "<!subteam^S1>"}]})
        )
        for event in (
            {"user": "U1", "channel": "G1", "channel_type": "mpim", "ts": "2.0", "thread_ts": "1.0"},
            {"user": "U1", "channel": "G1", "channel_type": "mpim", "ts": "3.0", "text": "<!subteam^S1>"},
            {"user": "U1", "channel": "D1", "channel_type": "im", "ts": "4.0", "text": "<!subteam^S1>"},
        ):
            asyncio.run(threads.on_message(event, client))
        assert post.await_count == 0 and ephemeral.await_count == 0
    finally:
        runtime.settings, runtime.bot_user_id = old


def test_helpers_respect_opt_out_ignore_prefix_and_mutes(tmp_path, monkeypatch):
    from bot.db import Database

    post = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    monkeypatch.setattr(threads, "post_ephemeral", ephemeral)
    db = Database(str(tmp_path / "quiet.db"))
    db.init()
    old = runtime.settings, runtime.bot_user_id, runtime.db
    client = SimpleNamespace(
        conversations_history=AsyncMock(return_value={"messages": [{"text": "<!subteam^S1|team> hi"}]})
    )
    reply = {"user": "U1", "channel": "C1", "channel_type": "channel", "ts": "2.0", "thread_ts": "1.0", "text": "ok"}
    top = {"user": "U1", "channel": "C1", "channel_type": "channel", "ts": "3.0", "text": "<!subteam^S1> :thread:"}
    try:
        runtime.settings = _settings(usergroup_guard=True, thread_helper=True)
        runtime.bot_user_id = "U_BOT"
        runtime.db = db

        db.opt_out("U1")
        asyncio.run(threads.on_message(reply, client))
        asyncio.run(threads.on_message(top, client))
        assert post.await_count == 0
        db.opt_in("U1")

        asyncio.run(threads.on_message({**top, "text": "# <!subteam^S1> :thread:"}, client))
        assert post.await_count == 0

        db.mute_place("1.0", kind="thread")
        asyncio.run(threads.on_message(reply, client))
        assert post.await_count == 0
        db.unmute_place("1.0")

        db.mute_place("C1")
        asyncio.run(threads.on_message(reply, client))
        asyncio.run(threads.on_message(top, client))
        assert post.await_count == 0
        assert ephemeral.await_count == 0
        db.unmute_place("C1")

        asyncio.run(threads.on_message(top, client))
        assert post.await_args.args[2] == ":thread: thread here!"
    finally:
        runtime.settings, runtime.bot_user_id, runtime.db = old
