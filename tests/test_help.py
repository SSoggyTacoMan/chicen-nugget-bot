import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.ai.gate import SafetyVerdict
from bot.db import Database
from bot.features import help as help_feature
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "help.db"))
    db.init()
    return db


def _settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    settings.ai_enabled = True
    settings.ai_model = "test-model"
    settings.slack_bot_token = "xoxb-test"
    settings.bot_name = "nugget"
    return settings


def test_faq_db_crud_and_search(tmp_path):
    db = _db(tmp_path)
    faq_id = db.add_faq("How do I verify?", "Use Hack Club Auth.")
    assert db.list_faq()[0]["question"] == "How do I verify?"
    assert db.search_faq("verify")[0]["id"] == faq_id
    assert db.search_faq("nothing") == []
    assert db.delete_faq(faq_id) is True
    assert db.list_faq() == []


def test_faq_command_add_list_remove(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        ack = AsyncMock()
        asyncio.run(
            help_feature.cmd_faq(
                ack,
                {
                    "user_id": "U_ADMIN",
                    "channel_id": "C1",
                    "text": "add How do I verify? | Use Hack Club Auth.",
                },
                client,
            )
        )
        assert "added FAQ entry" in client.chat_postEphemeral.await_args.kwargs["text"]
        client.reset_mock()
        asyncio.run(
            help_feature.cmd_faq(
                ack, {"user_id": "U_ADMIN", "channel_id": "C1", "text": "list"}, client
            )
        )
        assert "How do I verify?" in client.chat_postEphemeral.await_args.kwargs["text"]
        faq_id = db.list_faq()[0]["id"]
        client.reset_mock()
        asyncio.run(
            help_feature.cmd_faq(
                ack,
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": f"remove {faq_id}"},
                client,
            )
        )
        assert db.list_faq() == []
    finally:
        runtime.db, runtime.settings = old


def test_helpchannel_add_list_remove(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        ack = AsyncMock()
        asyncio.run(
            help_feature.cmd_helpchannel(
                ack,
                {
                    "user_id": "U_ADMIN",
                    "channel_id": "C1",
                    "text": "add <#C0123456789|help> ask",
                },
                client,
            )
        )
        assert db.is_help_channel("C0123456789")
        client.reset_mock()
        asyncio.run(
            help_feature.cmd_helpchannel(
                ack, {"user_id": "U_ADMIN", "channel_id": "C1", "text": "list"}, client
            )
        )
        assert "C0123456789" in client.chat_postEphemeral.await_args.kwargs["text"]
        client.reset_mock()
        asyncio.run(
            help_feature.cmd_helpchannel(
                ack,
                {
                    "user_id": "U_ADMIN",
                    "channel_id": "C1",
                    "text": "remove <#C0123456789|help>",
                },
                client,
            )
        )
        assert not db.is_help_channel("C0123456789")
    finally:
        runtime.db, runtime.settings = old


def test_help_channel_message_only_offers_a_prompt(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789")
    settings = _settings()
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        client = AsyncMock()
        asyncio.run(
            help_feature.on_help_message(
                {
                    "channel": "C0123456789",
                    "user": "U1",
                    "ts": "1.1",
                    "text": "how do i verify?",
                },
                client,
            )
        )
        client.chat_postEphemeral.assert_awaited_once()
        assert "first pass" in client.chat_postEphemeral.await_args.kwargs["text"]

        client.reset_mock()
        asyncio.run(
            help_feature.on_help_message(
                {
                    "channel": "C_OTHER",
                    "user": "U1",
                    "ts": "2.2",
                    "text": "hello",
                },
                client,
            )
        )
        client.chat_postEphemeral.assert_not_awaited()
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old


def test_suggest_mode_offers_a_faq_entry_without_ai(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789", mode="suggest")
    db.add_faq("How do I verify?", "Use Hack Club Auth.")
    settings = _settings()
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id, runtime.agent)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    runtime.agent = None
    try:
        client = AsyncMock()
        asyncio.run(
            help_feature.on_help_message(
                {
                    "channel": "C0123456789",
                    "user": "U1",
                    "ts": "1.1",
                    "text": "how do i verify?",
                },
                client,
            )
        )
        blocks = client.chat_postEphemeral.await_args.kwargs["blocks"]
        text = json.dumps(blocks)
        assert "FAQ suggestion" in text
        assert "Hack Club Auth" in text
        assert "Get an AI first pass" not in text
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id, runtime.agent = old


def test_suggest_mode_falls_back_to_the_button_when_nothing_matches(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789", mode="suggest")
    settings = _settings()
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        client = AsyncMock()
        asyncio.run(
            help_feature.on_help_message(
                {
                    "channel": "C0123456789",
                    "user": "U1",
                    "ts": "1.1",
                    "text": "how do i do the thing?",
                },
                client,
            )
        )
        blocks = client.chat_postEphemeral.await_args.kwargs["blocks"]
        assert "Get an AI first pass" in json.dumps(blocks)
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old


def test_help_ai_posts_a_labelled_answer(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789")
    db.add_faq("How do I verify?", "Use Hack Club Auth.")
    settings = _settings()
    agent = SimpleNamespace(
        complete=AsyncMock(return_value="from the FAQ: use Hack Club Auth.")
    )
    client = AsyncMock()
    client.conversations_replies.return_value = {
        "messages": [
            {"user": "U1", "ts": "1.1", "text": "how do i verify?"},
            {"user": "U2", "ts": "1.2", "text": "same question"},
        ]
    }
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "2.2"})
    gate = SimpleNamespace(review=AsyncMock(return_value=SafetyVerdict(allowed=True)))
    old = (
        runtime.db,
        runtime.settings,
        runtime.agent,
        runtime.bot_user_id,
        runtime.user_id,
        runtime.gate,
    )
    runtime.db, runtime.settings, runtime.agent = db, settings, agent
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    runtime.gate = gate
    help_feature._last_answer.clear()
    help_feature._last_seen.clear()
    try:
        body = {
            "user": {"id": "U1"},
            "channel": {"id": "C0123456789"},
            "actions": [{"value": "1.1"}],
        }
        asyncio.run(help_feature.on_help_ai(AsyncMock(), body, client))
        agent.complete.assert_awaited_once()
        text = client.chat_postMessage.await_args.kwargs["text"]
        assert "beta" in text
        assert "Hack Club Auth" in text
        rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="answer")
        assert rows[0]["message_ts"] == "2.2"
        assert client.reactions_add.await_count == 2
        gate.review.assert_awaited_once()

        # Asking again with no new replies should not run the model twice.
        client.conversations_replies.return_value = {
            "messages": [
                {"user": "U1", "ts": "1.1", "text": "how do i verify?"},
                {"user": "U_BOT", "ts": "2.2", "text": "from the FAQ"},
            ]
        }
        agent.complete.reset_mock()
        help_feature._last_answer.clear()
        asyncio.run(help_feature.on_help_ai(AsyncMock(), body, client))
        agent.complete.assert_not_awaited()
        assert "nothing new" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        (
            runtime.db,
            runtime.settings,
            runtime.agent,
            runtime.bot_user_id,
            runtime.user_id,
            runtime.gate,
        ) = old


def test_help_ai_holds_an_unsafe_answer(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789")
    settings = _settings()
    agent = SimpleNamespace(complete=AsyncMock(return_value="something unsafe"))
    gate = SimpleNamespace(
        review=AsyncMock(return_value=SafetyVerdict(allowed=False, unavailable=False))
    )
    client = AsyncMock()
    client.conversations_replies.return_value = {
        "messages": [{"user": "U1", "ts": "1.1", "text": "question"}]
    }
    old = (
        runtime.db,
        runtime.settings,
        runtime.agent,
        runtime.bot_user_id,
        runtime.user_id,
        runtime.gate,
    )
    runtime.db, runtime.settings, runtime.agent = db, settings, agent
    runtime.bot_user_id, runtime.user_id, runtime.gate = "U_BOT", "U_BOI", gate
    help_feature._last_answer.clear()
    help_feature._last_seen.clear()
    try:
        body = {
            "user": {"id": "U1"},
            "channel": {"id": "C0123456789"},
            "actions": [{"value": "1.1"}],
        }
        asyncio.run(help_feature.on_help_ai(AsyncMock(), body, client))
        client.chat_postMessage.assert_not_awaited()
        assert "can't post" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        (
            runtime.db,
            runtime.settings,
            runtime.agent,
            runtime.bot_user_id,
            runtime.user_id,
            runtime.gate,
        ) = old


def test_only_the_asker_can_start_the_first_pass(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789")
    settings = _settings()
    agent = SimpleNamespace(complete=AsyncMock(return_value="answer"))
    client = AsyncMock()
    client.conversations_replies.return_value = {
        "messages": [{"user": "U1", "ts": "1.1", "text": "question"}]
    }
    old = (runtime.db, runtime.settings, runtime.agent)
    runtime.db, runtime.settings, runtime.agent = db, settings, agent
    help_feature._last_answer.clear()
    help_feature._last_seen.clear()
    try:
        body = {
            "user": {"id": "U2"},
            "channel": {"id": "C0123456789"},
            "actions": [{"value": "1.1"}],
        }
        asyncio.run(help_feature.on_help_ai(AsyncMock(), body, client))
        agent.complete.assert_not_awaited()
        assert "only the person who asked" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        runtime.db, runtime.settings, runtime.agent = old


def test_faq_lookup_tool(tmp_path):
    from bot.ai.tools import Toolbox, ToolContext

    db = _db(tmp_path)
    db.add_faq("How do I verify?", "Use Hack Club Auth.")
    box = Toolbox(MagicMock(), db=db)
    ctx = ToolContext(
        db=db,
        settings=MagicMock(),
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        is_dm=False,
        is_owner=False,
        is_admin=False,
    )
    result = json.loads(asyncio.run(box.execute("faq_lookup", {"query": "verify"}, ctx)))
    assert result["entries"][0]["question"] == "How do I verify?"


def test_suggest_mode_escapes_faq_text(tmp_path):
    db = _db(tmp_path)
    db.add_help_channel("C0123456789", mode="suggest")
    db.add_faq("Q <!channel>", "A <@U999> <!here>")
    settings = _settings()
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id, runtime.agent)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    runtime.agent = None
    try:
        client = AsyncMock()
        asyncio.run(
            help_feature.on_help_message(
                {
                    "channel": "C0123456789",
                    "user": "U1",
                    "ts": "1.1",
                    "text": "Q <!channel>",
                },
                client,
            )
        )
        blocks = client.chat_postEphemeral.await_args.kwargs["blocks"]
        text = json.dumps(blocks)
        assert "<!channel>" not in text and "<@U999>" not in text and "<!here>" not in text
        assert "&lt;!channel&gt;" in text and "&lt;@U999&gt;" in text and "&lt;!here&gt;" in text
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id, runtime.agent = old
