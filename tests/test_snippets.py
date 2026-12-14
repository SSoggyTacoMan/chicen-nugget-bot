import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import snippets
from bot.features.snippets import expand, is_snippet_trigger, normalize_name
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "snippets.db"))
    db.init()
    return db


def _settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.can_moderate.side_effect = lambda user: user in {"U_ADMIN", "U_MOD"}
    return settings


def test_snippet_name_and_trigger():
    assert normalize_name("?Welcome") == "welcome"
    assert normalize_name("hello world") == "hello-world"
    assert normalize_name("bad!name") == ""
    assert is_snippet_trigger("?welcome hi")
    assert is_snippet_trigger("?welcome")
    assert not is_snippet_trigger("welcome")
    assert not is_snippet_trigger("what? welcome")


def test_snippet_db_crud_and_use(tmp_path):
    db = _db(tmp_path)
    db.add_snippet("welcome", "hey {user}", created_by="U1")
    assert db.snippet("welcome")["body"] == "hey {user}"
    assert db.list_snippets()[0]["uses"] == 0
    row = db.use_snippet("welcome")
    assert row["uses"] == 1
    assert db.search_snippets("welcome")[0]["name"] == "welcome"
    assert db.delete_snippet("welcome") is True
    assert db.snippet("welcome") is None


def test_snippet_command_add_list_remove(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        ack = AsyncMock()
        asyncio.run(
            snippets.cmd_snippet(
                ack,
                {
                    "user_id": "U_ADMIN",
                    "channel_id": "C1",
                    "text": "add welcome hey {user}, welcome!",
                },
                client,
            )
        )
        assert "added `?welcome`" in client.chat_postEphemeral.await_args.kwargs["text"]
        assert db.snippet("welcome") is not None
        client.reset_mock()
        asyncio.run(
            snippets.cmd_snippet(
                ack, {"user_id": "U_ADMIN", "channel_id": "C1", "text": "list"}, client
            )
        )
        assert "?welcome" in client.chat_postEphemeral.await_args.kwargs["text"]
        client.reset_mock()
        asyncio.run(
            snippets.cmd_snippet(
                ack,
                {"user_id": "U_ADMIN", "channel_id": "C1", "text": "remove welcome"},
                client,
            )
        )
        assert db.snippet("welcome") is None
    finally:
        runtime.db, runtime.settings = old


def test_snippet_message_expands_and_counts(tmp_path):
    db = _db(tmp_path)
    db.add_snippet("welcome", "hey {user}, welcome to {channel}!")
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "1.1"})
        asyncio.run(
            snippets.on_snippet_message(
                {
                    "channel": "C1",
                    "channel_type": "channel",
                    "user": "U_MOD",
                    "ts": "1.0",
                    "text": "?welcome",
                },
                client,
            )
        )
        text = client.chat_postMessage.await_args.kwargs["text"]
        assert "<@U_MOD>" in text
        assert "<#C1>" in text
        assert db.snippet("welcome")["uses"] == 1
    finally:
        runtime.db, runtime.settings = old


def test_snippet_ignores_unknown_and_non_staff(tmp_path):
    db = _db(tmp_path)
    db.add_snippet("welcome", "hello")
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        asyncio.run(
            snippets.on_snippet_message(
                {
                    "channel": "C1",
                    "channel_type": "channel",
                    "user": "U1",
                    "ts": "1.0",
                    "text": "?welcome",
                },
                client,
            )
        )
        client.chat_postMessage.assert_not_awaited()

        asyncio.run(
            snippets.on_snippet_message(
                {
                    "channel": "C1",
                    "channel_type": "channel",
                    "user": "U_MOD",
                    "ts": "1.0",
                    "text": "?unknown",
                },
                client,
            )
        )
        client.chat_postMessage.assert_not_awaited()
    finally:
        runtime.db, runtime.settings = old


def test_expand_placeholders():
    assert expand("{user} in {channel}", user_id="U1", channel_id="C1") == "<@U1> in <#C1>"


def test_snippet_body_mentions_are_disarmed_but_placeholders_still_expand(tmp_path):
    db = _db(tmp_path)
    db.add_snippet("evil", "ping <@U999> and <!channel>, hi {user}")
    settings = _settings()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "1.1"})
        asyncio.run(
            snippets.on_snippet_message(
                {
                    "channel": "C1",
                    "channel_type": "channel",
                    "user": "U_MOD",
                    "ts": "1.0",
                    "text": "?evil",
                },
                client,
            )
        )
        text = client.chat_postMessage.await_args.kwargs["text"]
        assert "<@U999>" not in text
        assert "&lt;@U999&gt;" in text
        assert "<!channel>" not in text
        assert "@channel" in text
        assert "<@U_MOD>" in text  # {user} placeholder still pings the invoker on purpose
    finally:
        runtime.db, runtime.settings = old
