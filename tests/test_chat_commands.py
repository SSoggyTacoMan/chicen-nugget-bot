"""Chat text that behaves like a /nugget command."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from bot.ai.tools import Toolbox, ToolContext
from bot.features import dm_chats, router, setup


def _ctx(client=None, **overrides) -> ToolContext:
    defaults = {
        "db": MagicMock(),
        "settings": MagicMock(),
        "client": client or AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_OWNER",
        "channel_id": "D1",
        "thread_ts": None,
        "is_dm": True,
        "is_owner": True,
        "is_admin": True,
        "approval_token": "test",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_natural_command_shapes():
    assert router.normalize_message_command("nugget start secret chat") == "secret"
    assert router.normalize_message_command("/nugget secret about rust") == "secret about rust"
    assert router.normalize_message_command("nugget set up welcomer") == "setup welcomer"
    assert router.normalize_message_command("nugget start a new chat about rust") == (
        "newchat about rust"
    )
    assert router.normalize_message_command("nugget remind 10m standup") == (
        "remind 10m standup"
    )
    assert router.normalize_message_command("nugget do the thing") is None


def test_typo_and_phrasing_normalization():
    assert router.normalize_message_command("nugget setp welcomer") == "setup welcomer"
    assert router.normalize_message_command("nugget secert chat") == "secret"
    assert router.normalize_message_command("nugget remnd me in 10m stretch") == (
        "remind in 10m stretch"
    )
    assert router.normalize_message_command("nugget start the timer for 10 minutes") == (
        "timer 10 minutes"
    )
    assert router.normalize_message_command("nugget help me debug") is None
    assert router.normalize_message_command("nugget help") == "help"


def test_bare_commands_only_when_allowed():
    assert router.normalize_message_command("setup welcome") is None
    assert router.normalize_message_command("setup welcome", allow_bare=True) == "setup welcome"


def test_secret_intent_understands_the_nugget_prefix():
    assert dm_chats.secret_intent("nugget start secret chat") == ("start", "")
    assert dm_chats.secret_intent("/nugget secret about rust") == ("start", "about rust")
    assert dm_chats.secret_intent("nugget end") == ("end", "")
    assert dm_chats.secret_intent("nugget end --burn") == ("burn", "")
    assert dm_chats.secret_intent("start a secret chat") == ("start", "")
    assert dm_chats.secret_intent("unrelated") is None


def test_chat_setup_guide_covers_welcome():
    script = setup.chat_setup_script("welcomer")
    assert script is not None
    assert "guided chat setup: welcome & ping group" in script
    assert "watched_channel_ids" in script
    assert "welcome_dm_enabled" in script
    assert "one short question per message" in script.lower()
    assert setup.chat_setup_area("set up welcomer") is None
    assert setup.chat_setup_area("Voice") == "voice"


def test_nugget_command_starts_a_guided_setup():
    box = Toolbox(MagicMock())
    out = asyncio.run(
        box.execute(
            "nugget_command",
            {"command": "nugget set up welcomer"},
            _ctx(),
        )
    )
    assert "guided chat setup: welcome & ping group" in out
    assert "watched_channel_ids" in out


def test_nugget_command_keeps_setup_out_of_channels():
    box = Toolbox(MagicMock())
    out = asyncio.run(
        box.execute(
            "nugget_command",
            {"command": "setup welcome"},
            _ctx(channel_id="C1", is_dm=False),
        )
    )
    assert "private" in out


def test_nugget_command_runs_a_real_subcommand():
    async def run():
        client = AsyncMock()
        client.chat_postMessage.return_value.data = {"ts": "1"}
        box = Toolbox(MagicMock())
        out = await box.execute(
            "nugget_command",
            {"command": "nugget fact"},
            _ctx(client),
        )
        assert "ran `/nugget fact`" in out
        assert client.chat_postMessage.await_count == 1
        assert "nugget fact" in client.chat_postMessage.await_args.kwargs["text"]

    asyncio.run(run())


def test_nugget_command_runs_forget_in_the_calling_channel(monkeypatch):
    from bot.features import router

    captured = {}

    async def fake_run(canonical, **kwargs):
        captured.update(canonical=canonical, **kwargs)
        return True, canonical

    monkeypatch.setattr(router, "run_command_text", fake_run)
    box = Toolbox(MagicMock())
    out = asyncio.run(
        box.execute(
            "nugget_command",
            {"command": "nugget forget all", "confirm": True},
            _ctx(channel_id="C1", is_dm=False),
        )
    )
    assert captured["channel_id"] == "C1"
    assert "ran `/nugget forget all`" in out


def test_nugget_command_rejects_string_false_confirmation():
    box = Toolbox(MagicMock())
    out = asyncio.run(
        box._tool_nugget_command(
            {"command": "nugget forget all", "confirm": "false"},
            _ctx(approval_token=""),
        )
    )
    assert "destructive" in out


def test_nugget_command_requires_confirmation_for_destructive_commands():
    async def run():
        client = AsyncMock()
        box = Toolbox(MagicMock())
        out = await box._tool_nugget_command(
            {"command": "nugget forget all"},
            _ctx(client, approval_token=""),
        )
        assert "destructive" in out
        client.chat_postMessage.assert_not_awaited()

    asyncio.run(run())


def test_nugget_command_rejects_recursive_ai_commands():
    box = Toolbox(MagicMock())
    out = asyncio.run(box.execute("nugget_command", {"command": "ask hi"}, _ctx()))
    assert "another AI turn" in out


def test_nugget_command_is_owner_only():
    box = Toolbox(MagicMock())
    out = asyncio.run(
        box.execute(
            "nugget_command",
            {"command": "nugget fact"},
            _ctx(is_owner=False, is_admin=False),
        )
    )
    assert "owner" in out


def test_nugget_command_posts_with_the_active_identity():
    async def run():
        boi = AsyncMock()
        boi.chat_postMessage.return_value.data = {"ts": "1"}
        bot = AsyncMock()
        box = Toolbox(MagicMock())
        out = await box.execute(
            "nugget_command",
            {"command": "nugget fact"},
            _ctx(boi, bot_client=bot),
        )
        assert "ran `/nugget fact`" in out
        boi.chat_postMessage.assert_awaited()
        bot.chat_postMessage.assert_not_awaited()

    asyncio.run(run())


def test_forget_query_parsing():
    from bot.features import ai_commands

    assert ai_commands._forget_query("everything about coffee") == ("coffee", True)
    assert ai_commands._forget_query("all about coffee") == ("coffee", True)
    assert ai_commands._forget_query("about coffee") == ("coffee", False)
    assert ai_commands._forget_query("coffee") == ("coffee", False)
    assert ai_commands._forget_query("about") == ("", False)
    assert ai_commands._forget_query("everything about coffee\nand tea") == (
        "coffee\nand tea",
        True,
    )


def test_forget_command_trims_recent_and_topic_turns(tmp_path, monkeypatch):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.is_admin.return_value = True
    settings.private_access = lambda user: user == "U_OWNER"
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        db.set_active_dm_chat("U_OWNER", "111.222")
        conversation = "dm:U_OWNER:111.222"
        db.add_message(conversation, "user", "U_OWNER", "one")
        db.add_message(conversation, "assistant", "U_BOT", "two")
        db.add_message(conversation, "user", "U_OWNER", "three")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "2"},
                AsyncMock(),
            )
        )
        assert "wiped *2* most recent stored turns" in posted[-1]
        assert [row["text"] for row in db.history(conversation, 10)] == ["one"]

        # An explicit thread wins over the active chat.
        db.add_message("dm:U_OWNER:999.888", "user", "U_OWNER", "thread one")
        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "D1",
                    "user_id": "U_OWNER",
                    "text": "1",
                    "thread_ts": "999.888",
                },
                AsyncMock(),
            )
        )
        assert db.history("dm:U_OWNER:999.888", 10) == []
        assert [row["text"] for row in db.history(conversation, 10)] == ["one"]

        db.add_message(conversation, "user", "U_OWNER", "coffee order")
        db.add_message(conversation, "assistant", "U_BOT", "noted coffee")
        db.add_message("dm:U_OWNER:999.888", "user", "U_OWNER", "coffee elsewhere")
        db.add_note("U_OWNER", "likes coffee")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "D1",
                    "user_id": "U_OWNER",
                    "text": "everything about coffee",
                },
                AsyncMock(),
            )
        )
        assert "stored turns" in posted[-1]
        assert "every saved chat" in posted[-1]
        assert "coffee" not in posted[-1]
        assert [row["text"] for row in db.history(conversation, 10)] == ["one"]
        assert db.history("dm:U_OWNER:999.888", 10) == []
        assert db.search_notes("coffee") == []

        db.add_message(conversation, "user", "U_OWNER", "-5 marker")
        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "-5"},
                AsyncMock(),
            )
        )
        assert "number between 1 and 200" in posted[-1]
        assert any(row["text"] == "-5 marker" for row in db.history(conversation, 10))

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "²"},
                AsyncMock(),
            )
        )
        assert "number between 1 and 200" in posted[-1]

        db.add_message(conversation, "user", "U_OWNER", "keep everything")
        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "everything"},
                AsyncMock(),
            )
        )
        assert "did you mean" in posted[-1]
        assert any(
            row["text"] == "keep everything"
            for row in db.history(conversation, 10)
        )
    finally:
        runtime.db, runtime.settings = old


def test_forget_command_clears_boi_memory(tmp_path, monkeypatch):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget_boi.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.private_access = lambda user: user == "U_OWNER"
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        db.set_active_dm_chat("U_OWNER", "111.222")
        bot_chat = "dm:U_OWNER:111.222"
        boi_chat = "user_dm:U_OWNER"
        db.add_message(bot_chat, "user", "U_OWNER", "bot one")
        db.add_message(boi_chat, "user", "U_OWNER", "boi one")
        db.add_message(boi_chat, "assistant", "U_BOT", "boi two")
        db.add_message(boi_chat, "assistant", "U_BOT", "boi three")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "2"},
                AsyncMock(),
            )
        )
        assert "wiped *3* most recent stored turns" in posted[-1]
        assert db.history(bot_chat, 10) == []
        assert [row["text"] for row in db.history(boi_chat, 10)] == ["boi one"]

        db.add_message(boi_chat, "user", "U_OWNER", "coffee boi")
        db.add_message(boi_chat, "assistant", "U_BOT", "noted coffee")
        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "D1",
                    "user_id": "U_OWNER",
                    "text": "about coffee",
                },
                AsyncMock(),
            )
        )
        assert [row["text"] for row in db.history(boi_chat, 10)] == ["boi one"]

        db.add_message(bot_chat, "user", "U_OWNER", "bot last")
        db.add_message(boi_chat, "user", "U_OWNER", "boi last")
        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "D1", "user_id": "U_OWNER", "text": "all"},
                AsyncMock(),
            )
        )
        assert db.history(bot_chat, 10) == []
        assert db.history(boi_chat, 10) == []
    finally:
        runtime.db, runtime.settings = old


def test_forget_command_non_private_user_cannot_touch_other_chats_or_notes(
    tmp_path, monkeypatch
):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget_guest.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.is_admin.return_value = False
    settings.private_access = lambda user: False
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        guest_chat = "dm:U_GUEST:222.333"
        db.set_active_dm_chat("U_GUEST", "222.333")
        db.add_message(guest_chat, "user", "U_GUEST", "coffee order")
        db.add_message(guest_chat, "assistant", "U_BOT", "noted coffee")
        db.add_message("dm:U_OWNER:111.222", "user", "U_OWNER", "coffee secret")
        db.add_message("dm:U_GUEST:999.888", "user", "U_GUEST", "coffee elsewhere")
        db.add_note("U_OWNER", "likes coffee")
        db.add_note("U_GUEST", "guest coffee")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "D2",
                    "user_id": "U_GUEST",
                    "text": "everything about coffee",
                },
                AsyncMock(),
            )
        )

        assert db.history(guest_chat, 10) == []
        assert db.history("dm:U_OWNER:111.222", 10)
        assert db.history("dm:U_GUEST:999.888", 10)
        assert db.search_notes("coffee")
        assert "every saved chat" not in posted[-1]
    finally:
        runtime.db, runtime.settings = old


def test_forget_all_in_a_channel_still_wipes_the_whole_channel(tmp_path, monkeypatch):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget_channel.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.is_admin.return_value = True
    settings.private_access = lambda user: False
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        db.add_message("ch:C1:111", "user", "U1", "thread one")
        db.add_message("ch:C1:222", "user", "U1", "thread two")
        db.add_message("user_ch:C1:111", "user", "U1", "boi thread one")
        db.add_message("user_ch:C1:222", "user", "U1", "boi thread two")
        db.add_message("mpim:C1", "user", "U1", "legacy mpim")
        db.add_message("user_mpim:C1", "user", "U1", "boi mpim")
        db.add_message("ch:C2:333", "user", "U1", "other channel")
        db.add_note("U_OWNER", "coffee note")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U_ADMIN", "text": "all"},
                AsyncMock(),
            )
        )

        assert db.history("ch:C1:111", 10) == []
        assert db.history("ch:C1:222", 10) == []
        assert db.history("user_ch:C1:111", 10) == []
        assert db.history("user_ch:C1:222", 10) == []
        assert db.history("mpim:C1", 10) == []
        assert db.history("user_mpim:C1", 10) == []
        assert db.history("ch:C2:333", 10)
        assert db.search_notes("coffee")
        assert "every ai thread" in posted[-1]
    finally:
        runtime.db, runtime.settings = old


def test_forget_command_handles_mpim_threads(tmp_path, monkeypatch):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget_mpim.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.is_admin.return_value = True
    settings.private_access = lambda user: False
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        db.add_message("mpim:G1:111", "user", "U1", "coffee one")
        db.add_message("mpim:G1:111", "assistant", "B1", "coffee two")
        db.add_message("mpim:G1:222", "user", "U1", "coffee three")
        db.add_message("user_mpim:G1", "user", "U1", "coffee boi mpim")
        db.add_message("user_ch:G1:111", "user", "U1", "coffee boi thread")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "G1",
                    "user_id": "U_ADMIN",
                    "thread_ts": "111",
                    "text": "about coffee",
                },
                AsyncMock(),
            )
        )
        assert db.history("mpim:G1:111", 10) == []
        assert db.history("user_mpim:G1", 10) == []
        assert db.history("user_ch:G1:111", 10) == []
        assert db.history("mpim:G1:222", 10)

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {"channel_id": "G1", "user_id": "U_ADMIN", "text": "all"},
                AsyncMock(),
            )
        )
        assert db.history("mpim:G1:222", 10) == []
        assert db.history("user_mpim:G1", 10) == []
        assert "every ai thread" in posted[-1]
    finally:
        runtime.db, runtime.settings = old


def test_forget_everything_about_in_a_channel_owner_searches_every_chat(
    tmp_path, monkeypatch
):
    from bot.db import Database
    from bot.features import ai_commands
    from bot.runtime import runtime

    db = Database(str(tmp_path / "forget_channel_all.db"))
    db.init()
    settings = MagicMock()
    settings.data_dir = tmp_path
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = False
    settings.private_access = lambda user: user == "U_OWNER"
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    posted = []

    async def fake_post_ephemeral(client, channel, user, text):
        posted.append(text)

    monkeypatch.setattr(ai_commands, "post_ephemeral", fake_post_ephemeral)
    try:
        db.add_message("ch:C1:111", "user", "U1", "coffee thread")
        db.add_message("ch:C2:222", "user", "U1", "coffee other channel")
        db.add_message("dm:U_OWNER", "user", "U_OWNER", "coffee dm")
        db.add_note("U_OWNER", "likes coffee")

        asyncio.run(
            ai_commands.cmd_forget(
                AsyncMock(),
                {
                    "channel_id": "C1",
                    "user_id": "U_OWNER",
                    "text": "everything about coffee",
                },
                AsyncMock(),
            )
        )

        assert db.history("ch:C1:111", 10) == []
        assert db.history("ch:C2:222", 10) == []
        assert db.history("dm:U_OWNER", 10) == []
        assert db.search_notes("coffee") == []
        assert "every saved chat" in posted[-1]
    finally:
        runtime.db, runtime.settings = old


def test_dm_reminders_deliver_as_boi(monkeypatch):
    from bot.features import scheduler
    from bot.runtime import runtime

    calls = []

    async def fake_post(client, channel, text, **kwargs):
        calls.append((client, channel, text))
        return {"ts": "1"}

    monkeypatch.setattr(scheduler, "post", fake_post)
    monkeypatch.setattr(runtime, "client", object())
    monkeypatch.setattr(runtime, "user_client", object())

    asyncio.run(
        scheduler._deliver(
            {"id": 1, "kind": "timer", "target": "dm:U1", "text": "stand up"}
        )
    )

    assert calls == [(runtime.user_client, "U1", "stand up")]


def test_dm_reminders_fall_back_to_the_bot(monkeypatch):
    from bot.features import scheduler
    from bot.runtime import runtime

    calls = []

    async def fake_post(client, channel, text, **kwargs):
        calls.append(client)
        return None if client is runtime.user_client else {"ts": "1"}

    monkeypatch.setattr(scheduler, "post", fake_post)
    bot = object()
    monkeypatch.setattr(runtime, "client", bot)
    monkeypatch.setattr(runtime, "user_client", object())

    asyncio.run(
        scheduler._deliver(
            {"id": 1, "kind": "timer", "target": "dm:U1", "text": "stand up"}
        )
    )

    assert calls == [runtime.user_client, bot]


def test_bot_config_accepts_welcome_and_watcher_keys():
    async def run():
        db = MagicMock()
        box = Toolbox(MagicMock())
        ctx = _ctx(db=db)

        out = await box.execute(
            "bot_config",
            {"action": "set", "key": "welcome_dm_enabled", "value": "off"},
            ctx,
        )
        assert "updated" in out
        db.kv_set.assert_any_call("config:welcome_dm_enabled", "false")

        await box.execute(
            "bot_config",
            {"action": "set", "key": "watch_urls", "value": "https://example.com"},
            ctx,
        )
        db.kv_set.assert_any_call("config:watch_urls", "https://example.com")

        await box.execute(
            "bot_config",
            {"action": "set", "key": "usergroup_id", "value": "off"},
            ctx,
        )
        db.kv_set.assert_any_call("config:usergroup_id", "")

    asyncio.run(run())


def test_bot_config_supports_ping_only_and_ambient_whitelist():
    async def run():
        db = MagicMock()
        box = Toolbox(MagicMock())
        ctx = _ctx(db=db)

        out = await box.execute(
            "bot_config",
            {"action": "set", "key": "ambient_ai", "value": "off"},
            ctx,
        )
        assert "only answer pings" in out
        db.kv_set.assert_any_call("config:ambient_ai", "false")

        out = await box.execute(
            "bot_config",
            {"action": "set", "key": "ambient_channel", "value": "*"},
            ctx,
        )
        assert "everywhere" in out
        db.kv_set.assert_any_call("config:ambient_channels", "*")
        db.kv_set.assert_any_call("config:ambient_ai", "true")

    asyncio.run(run())


def test_help_output_is_chunked_within_slacks_text_limit():
    """HELP exceeds one Slack message; _say hands it to post_ephemeral whole
    and slack_api splits it into labeled chunks (covered in
    test_slack_api_retry.py::test_post_ephemeral_splits_oversized_text)."""
    from unittest.mock import patch

    from bot.features.commands import HELP, cmd_help
    from bot.utils.text import MAX_SLACK_TEXT

    assert len(HELP) > MAX_SLACK_TEXT  # otherwise this test guards nothing

    posted = []

    async def fake_ephemeral(client, channel, user, text, **kwargs):
        posted.append(text)
        return True

    async def run():
        with patch("bot.features.commands.post_ephemeral", new=fake_ephemeral):
            await cmd_help(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U1", "text": "all"},
                AsyncMock(),
            )

    asyncio.run(run())
    # one handoff of the formatted help; the central chunker does the split
    assert len(posted) == 1
    assert "`/nugget roll 2d6+3`" in posted[0]
    assert "`/nugget choose" in posted[0]


def test_roll_coin_renders_heads_or_tails():
    import asyncio
    from unittest.mock import AsyncMock, patch

    from bot.features import commands

    posted = []

    async def fake_post(client, channel, text, **kw):
        posted.append(text)
        return {"ok": True, "ts": "1.0"}

    async def fake_say(client, command, text, **kw):
        posted.append(text)

    class R:
        notation = "d2"
        total = 1
        breakdown = "[1]"

    with patch.object(commands, "post", new=fake_post), patch.object(
        commands, "_say", new=fake_say
    ), patch.object(commands.dice, "roll", return_value=R()):
        asyncio.run(
            commands.cmd_roll(
                AsyncMock(), {"channel_id": "C1", "user_id": "U1", "text": "coin"}, AsyncMock()
            )
        )
    assert "flipped a coin: *heads*" in posted[-1]


def test_router_has_flip_alias():
    from bot.features import router

    handler, rest = router.resolve("flip")
    assert handler is not None
    handler, rest = router.resolve("coinflip")
    assert handler is not None


def test_whois_escapes_profile_fields(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, patch

    from bot.features import commands

    user = {
        "id": "U1",
        "name": "evil",
        "tz": "Europe/Berlin",
        "tz_label": "CET <!channel>",
        "is_bot": False,
        "is_admin": False,
        "profile": {"display_name": "bad <@U999>", "title": "dev <!here>"},
    }
    said = []

    async def fake_say(client, command, text, **kw):
        said.append(text)

    with patch.object(commands, "user_info", new=AsyncMock(return_value=user)), patch.object(
        commands, "_say", new=fake_say
    ):
        asyncio.run(
            commands.cmd_whois(
                AsyncMock(),
                {"text": "@U1", "channel_id": "C1", "user_id": "U9"},
                AsyncMock(),
            )
        )
    out = said[-1]
    assert "<@U999>" not in out and "<!channel>" not in out and "<!here>" not in out
    assert "&lt;@U999&gt;" in out and "&lt;!channel&gt;" in out and "&lt;!here&gt;" in out
    assert "<@U1>" in out  # the intentional mention stays


def test_every_command_handler_is_documented_in_readme_and_help():
    import re
    from pathlib import Path

    from bot.features import router
    from bot.features.commands import HELP

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(
        encoding="utf-8"
    ).lower()
    help_l = HELP.lower()

    # SUBCOMMANDS maps canonical names and aliases to handlers; a handler is
    # documented when at least one of its names appears as a word.
    by_handler: dict = {}
    for name, handler in router.SUBCOMMANDS.items():
        by_handler.setdefault(handler, []).append(name.lower())

    def undocumented(doc: str) -> list[str]:
        missing = []
        for handler, names in by_handler.items():
            if not any(re.search(rf"\b{re.escape(n)}\b", doc) for n in names):
                missing.append(names[0])
        return missing

    assert undocumented(readme) == [], undocumented(readme)
    assert undocumented(help_l) == [], undocumented(help_l)
