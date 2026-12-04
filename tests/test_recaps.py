import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import recaps
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "recaps.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "owner_user_id": "U_OWNER",
        "recap_channel_id": "C_RECAP",
        "recap_private_channel_id": "C_PRIVATE",
        "recap_ping": "",
        "recap_private_ping": "",
        "is_admin": lambda user: user == "U_ADMIN",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_recap_message_count_reports_singular_plural_and_failures(monkeypatch):
    monkeypatch.setattr(recaps.message_stats, "day_for_ts", lambda ts: date(2026, 12, 4))
    count = AsyncMock(return_value=3)
    monkeypatch.setattr(recaps.message_stats, "messages_sent_cached", count)
    assert asyncio.run(recaps.recap_message_count("1.1")) == " · you sent *3* messages that day"

    count.return_value = 1
    assert "1* message that day" in asyncio.run(recaps.recap_message_count("1.1"))

    count.return_value = -1
    assert asyncio.run(recaps.recap_message_count("1.1")) == ""

    count.side_effect = RuntimeError("stats down")
    assert asyncio.run(recaps.recap_message_count("1.1")) == ""


def test_public_prompt_posts_and_reacts(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value={"ts": "1.1"})
        react = AsyncMock()
        monkeypatch.setattr(recaps, "post", post)
        monkeypatch.setattr(recaps, "react", react)

        result = asyncio.run(recaps.post_public_prompt(SimpleNamespace()))
        assert result == {"ts": "1.1"}
        assert "<@U_OWNER>" in post.await_args.args[2]
        assert post.await_args.kwargs["blocks"][1]["type"] == "actions"
        react.assert_awaited_once_with(
            post.await_args.args[0], "C_RECAP", "1.1", "zzz"
        )
    finally:
        runtime.db, runtime.settings = old


def test_public_prompt_skips_missing_or_disabled_channels(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock()
        monkeypatch.setattr(recaps, "post", post)
        monkeypatch.setattr(recaps, "recap_channel_id", lambda: None)
        assert asyncio.run(recaps.post_public_prompt(SimpleNamespace())) is None

        monkeypatch.setattr(recaps, "recap_channel_id", lambda: "C_RECAP")
        db.kv_set("config:recaps:C_RECAP", "false")
        assert asyncio.run(recaps.post_public_prompt(SimpleNamespace())) is None

        db.kv_del("config:recaps:C_RECAP")
        runtime.settings = _settings(owner_user_id="")
        assert asyncio.run(recaps.post_public_prompt(SimpleNamespace())) is None
        assert post.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def test_public_prompt_returns_none_when_posting_fails(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value=None)
        react = AsyncMock()
        monkeypatch.setattr(recaps, "post", post)
        monkeypatch.setattr(recaps, "react", react)
        assert asyncio.run(recaps.post_public_prompt(SimpleNamespace())) is None
        assert react.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def test_private_prompt_uses_the_override_and_includes_the_public_link(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    db.kv_set("config:recap_private_channel_id", "C_OVERRIDE")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value={"ts": "2.2"})
        react = AsyncMock()
        monkeypatch.setattr(recaps, "post", post)
        monkeypatch.setattr(recaps, "react", react)

        result = asyncio.run(
            recaps.post_private_prompt(SimpleNamespace(), "https://slack/permalink")
        )
        assert result == {"ts": "2.2"}
        assert post.await_args.args[1] == "C_OVERRIDE"
        assert "https://slack/permalink" in post.await_args.args[2]
        react.assert_awaited_once_with(
            post.await_args.args[0], "C_OVERRIDE", "2.2", "zzz"
        )
    finally:
        runtime.db, runtime.settings = old


def test_private_prompt_skips_unconfigured_and_disabled_channels(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(recap_private_channel_id=None)
    try:
        post = AsyncMock()
        monkeypatch.setattr(recaps, "post", post)
        assert asyncio.run(recaps.post_private_prompt(SimpleNamespace())) is None

        runtime.settings = _settings()
        db.kv_set("config:recaps:C_PRIVATE", "false")
        assert asyncio.run(recaps.post_private_prompt(SimpleNamespace())) is None

        db.kv_del("config:recaps:C_PRIVATE")
        runtime.settings = _settings(owner_user_id="")
        assert asyncio.run(recaps.post_private_prompt(SimpleNamespace())) is None
        assert post.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def test_public_done_is_owner_only(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        tell = AsyncMock()
        monkeypatch.setattr(recaps, "_tell", tell)
        body = {
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "1.1"},
        }
        asyncio.run(recaps.on_public_done(AsyncMock(), body, SimpleNamespace()))
        assert "only <@U_OWNER>" in tell.await_args.args[2]
    finally:
        runtime.db, runtime.settings = old


def test_public_done_finishes_stores_and_starts_the_private_prompt(
    tmp_path, monkeypatch
):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings(recap_ping="S_PING")
    try:
        finish = AsyncMock()
        store = AsyncMock()
        permalink = AsyncMock(return_value="https://slack/permalink")
        count = AsyncMock(return_value=" · you sent *3* messages that day")
        post = AsyncMock()
        private = AsyncMock()
        monkeypatch.setattr(recaps, "_finish", finish)
        monkeypatch.setattr(recaps, "_store_recap", store)
        monkeypatch.setattr(recaps, "_recap_permalink", permalink)
        monkeypatch.setattr(recaps, "recap_message_count", count)
        monkeypatch.setattr(recaps, "post", post)
        monkeypatch.setattr(recaps, "post_private_prompt", private)

        body = {
            "user": {"id": "U_OWNER"},
            "channel": {"id": "C1"},
            "message": {"ts": "1.1"},
        }
        asyncio.run(recaps.on_public_done(AsyncMock(), body, SimpleNamespace()))
        finish.assert_awaited_once()
        store.assert_awaited_once()
        text = post.await_args.args[2]
        assert "https://slack/permalink" in text
        assert "3* messages" in text
        assert "<!subteam^S_PING>" in text
        private.assert_awaited_once_with(post.await_args.args[0], "https://slack/permalink")
    finally:
        runtime.db, runtime.settings = old


def test_public_done_reports_failures(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        monkeypatch.setattr(
            recaps, "_finish", AsyncMock(side_effect=RuntimeError("boom"))
        )
        tell = AsyncMock()
        monkeypatch.setattr(recaps, "_tell", tell)
        body = {
            "user": {"id": "U_OWNER"},
            "channel": {"id": "C1"},
            "message": {"ts": "1.1"},
        }
        asyncio.run(recaps.on_public_done(AsyncMock(), body, SimpleNamespace()))
        assert "couldn't finish the recap" in tell.await_args.args[2]

        # A body without a channel or timestamp is ignored.
        tell.reset_mock()
        asyncio.run(
            recaps.on_public_done(
                AsyncMock(), {"user": {"id": "U_OWNER"}}, SimpleNamespace()
            )
        )
        assert tell.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def test_private_done_finishes_and_reports_failures(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings(recap_private_ping="S_PRIV")
    try:
        finish = AsyncMock()
        store = AsyncMock()
        permalink = AsyncMock(return_value="https://slack/private")
        post = AsyncMock()
        monkeypatch.setattr(recaps, "_finish", finish)
        monkeypatch.setattr(recaps, "_store_recap", store)
        monkeypatch.setattr(recaps, "_recap_permalink", permalink)
        monkeypatch.setattr(recaps, "post", post)

        body = {
            "user": {"id": "U_OWNER"},
            "channel": {"id": "C1"},
            "message": {"ts": "1.1"},
        }
        asyncio.run(recaps.on_private_done(AsyncMock(), body, SimpleNamespace()))
        finish.assert_awaited_once()
        store.assert_awaited_once()
        text = post.await_args.args[2]
        assert "https://slack/private" in text
        assert "<!subteam^S_PRIV>" in text

        monkeypatch.setattr(
            recaps, "_finish", AsyncMock(side_effect=RuntimeError("boom"))
        )
        tell = AsyncMock()
        monkeypatch.setattr(recaps, "_tell", tell)
        asyncio.run(recaps.on_private_done(AsyncMock(), body, SimpleNamespace()))
        assert "couldn't finish the private recap" in tell.await_args.args[2]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_recap_checks_admin_and_target(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(recaps, "post_ephemeral", ephemeral)
        asyncio.run(
            recaps.cmd_recap(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only admins" in ephemeral.await_args.args[3]

        monkeypatch.setattr(recaps, "recap_channel_id", lambda: None)
        asyncio.run(
            recaps.cmd_recap(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "recaps are off" in ephemeral.await_args.args[3]

        monkeypatch.setattr(recaps, "recap_channel_id", lambda: "C_RECAP")
        monkeypatch.setattr(
            recaps, "post_public_prompt", AsyncMock(return_value={"ts": "1.1"})
        )
        asyncio.run(
            recaps.cmd_recap(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "recap prompt sent" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            recaps, "post_public_prompt", AsyncMock(return_value=None)
        )
        asyncio.run(
            recaps.cmd_recap(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "couldn't post" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_cmd_journal_is_owner_only_and_reads_ranges(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(recaps, "post_ephemeral", ephemeral)
        asyncio.run(
            recaps.cmd_journal(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "D1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        runtime.db = None
        asyncio.run(
            recaps.cmd_journal(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": ""},
                SimpleNamespace(),
            )
        )
        assert "database isn't ready" in ephemeral.await_args.args[3]

        runtime.db = db
        monkeypatch.setattr(recaps.message_stats, "today", lambda: date(2026, 12, 4))
        monkeypatch.setattr(recaps.message_stats, "parse_day", lambda text: None)
        asyncio.run(
            recaps.cmd_journal(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "nonsense"},
                SimpleNamespace(),
            )
        )
        assert "use `/nugget journal" in ephemeral.await_args.args[3]

        db.add_recap_entry(
            user_id="U_OWNER",
            day="2026-12-04",
            text="shipped the thing",
            kind="public",
            channel_id="C1",
            message_ts="1.1",
        )
        asyncio.run(
            recaps.cmd_journal(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "7d"},
                SimpleNamespace(),
            )
        )
        assert "shipped the thing" in ephemeral.await_args.args[3]
        assert "*2026-12-04* · public" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            recaps.message_stats, "parse_day", lambda text: date(2026, 12, 5)
        )
        asyncio.run(
            recaps.cmd_journal(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "yesterday"},
                SimpleNamespace(),
            )
        )
        assert "no recap entries" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_recap_helpers_update_messages_and_find_replies(tmp_path, monkeypatch):
    update = AsyncMock()
    unreact = AsyncMock()
    react = AsyncMock()
    monkeypatch.setattr(recaps, "update", update)
    monkeypatch.setattr(recaps, "unreact", unreact)
    monkeypatch.setattr(recaps, "react", react)

    body = {
        "message": {
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "hi"}},
                {"type": "actions", "elements": []},
            ]
        }
    }
    asyncio.run(recaps._finish(SimpleNamespace(), body, "C1", "1.1", "done"))
    assert update.await_args.kwargs["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}
    ]
    unreact.assert_awaited_once()
    react.assert_awaited_once()

    update.reset_mock()
    asyncio.run(recaps._finish(SimpleNamespace(), {}, "C1", "1.1", "done"))
    assert update.await_args.kwargs["blocks"][0]["text"]["text"] == "done"

    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        client = SimpleNamespace(
            conversations_replies=AsyncMock(
                return_value={
                    "messages": [
                        {"user": "U_OWNER", "ts": "1.0", "text": "prompt"},
                        {"user": "U_OWNER", "ts": "2.0", "text": "reply"},
                        {"user": "U1", "ts": "3.0", "text": "other"},
                    ]
                }
            )
        )
        reply = asyncio.run(recaps._recap_reply(client, "C1", "1.0"))
        assert reply["ts"] == "2.0"

        client.conversations_replies.side_effect = RuntimeError("slack down")
        assert asyncio.run(recaps._recap_reply(client, "C1", "1.0")) is None
    finally:
        runtime.db, runtime.settings = old


def test_store_recap_and_permalink_use_the_owner_reply(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        client = SimpleNamespace(
            conversations_replies=AsyncMock(
                return_value={
                    "messages": [
                        {"user": "U_OWNER", "ts": "2.0", "text": "my recap"},
                    ]
                }
            ),
            chat_getPermalink=AsyncMock(
                return_value={"permalink": "https://slack/2.0"}
            ),
        )
        monkeypatch.setattr(recaps.message_stats, "day_for_ts", lambda ts: date(2026, 12, 4))
        asyncio.run(recaps._store_recap(client, "C1", "1.0", "public"))
        rows = db.recap_entries("U_OWNER", day="2026-12-04")
        assert rows[0]["text"] == "my recap"
        assert rows[0]["kind"] == "public"

        assert (
            asyncio.run(recaps._recap_permalink(client, "C1", "1.0"))
            == "https://slack/2.0"
        )
        assert client.chat_getPermalink.await_args.kwargs["message_ts"] == "2.0"

        client.chat_getPermalink.side_effect = RuntimeError("no permalink")
        assert asyncio.run(recaps._recap_permalink(client, "C1", "1.0")) is None
    finally:
        runtime.db, runtime.settings = old


def test_store_recap_skips_missing_db_owner_reply_or_text(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = None, _settings()
    try:
        asyncio.run(recaps._store_recap(SimpleNamespace(), "C1", "1.0", "public"))
    finally:
        runtime.db, runtime.settings = old

    db = _db(tmp_path)
    runtime.db, runtime.settings = db, _settings(owner_user_id="")
    try:
        asyncio.run(recaps._store_recap(SimpleNamespace(), "C1", "1.0", "public"))
        runtime.settings = _settings()
        client = SimpleNamespace(
            conversations_replies=AsyncMock(return_value={"messages": []})
        )
        asyncio.run(recaps._store_recap(client, "C1", "1.0", "public"))
        client.conversations_replies.return_value = {
            "messages": [{"user": "U_OWNER", "ts": "2.0", "text": "  "}]
        }
        asyncio.run(recaps._store_recap(client, "C1", "1.0", "public"))
        assert db.recap_entries("U_OWNER") == []
    finally:
        runtime.db, runtime.settings = old


def test_message_ref_and_tell_helpers():
    assert recaps._message_ref(
        {"channel": {"id": "C1"}, "message": {"ts": "1.1"}}
    ) == ("C1", "1.1")
    assert recaps._message_ref(
        {"container": {"channel_id": "C2", "message_ts": "2.2"}}
    ) == ("C2", "2.2")
    assert recaps._message_ref({}) == (None, None)

    post_ephemeral = AsyncMock()
    import bot.features.recaps as recaps_module

    old = recaps_module.post_ephemeral
    recaps_module.post_ephemeral = post_ephemeral
    try:
        asyncio.run(
            recaps._tell(
                {"channel": {"id": "C1"}, "user": {"id": "U1"}},
                SimpleNamespace(),
                "hello",
            )
        )
        assert post_ephemeral.await_args.args[2:] == ("U1", "hello")
        post_ephemeral.reset_mock()
        asyncio.run(recaps._tell({}, SimpleNamespace(), "hello"))
        assert post_ephemeral.await_count == 0
    finally:
        recaps_module.post_ephemeral = old
