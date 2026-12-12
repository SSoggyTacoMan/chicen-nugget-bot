import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features.feedback import format_quality, record_answer, record_rating
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "feedback.db"))
    db.init()
    return db


def test_feedback_upsert_and_answer_lookup(tmp_path):
    db = _db(tmp_path)
    db.add_feedback(
        message_ts="1.1",
        channel_id="C1",
        user_id="U1",
        rating=1,
        kind="rating",
    )
    db.add_feedback(
        message_ts="1.1",
        channel_id="C1",
        user_id="U1",
        rating=-1,
        kind="rating",
    )
    rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating")
    assert len(rows) == 1
    assert rows[0]["rating"] == -1


def test_record_answer_and_rating_copy_metadata(tmp_path):
    db = _db(tmp_path)
    record_answer(
        db,
        message_ts="2.2",
        channel_id="C1",
        thread_ts="1.1",
        meta={
            "author_id": "B1",
            "model": "test-model",
            "tools": ["search_slack", "fetch_url"],
            "latency_ms": 1234,
            "cost_usd": 0.02,
        },
    )
    answer = db.feedback_answer("2.2")
    assert answer["model"] == "test-model"
    assert json.loads(answer["tools"]) == ["search_slack", "fetch_url"]

    record_rating(
        db,
        message_ts="2.2",
        channel_id="C1",
        thread_ts=None,
        user_id="U2",
        rating=1,
    )
    rating = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating")[0]
    assert rating["thread_ts"] == "1.1"
    assert rating["model"] == "test-model"
    assert rating["latency_ms"] == 1234
    assert rating["cost_usd"] == 0.02


def test_removing_a_rating_reaction_clears_it(tmp_path):
    from bot.features.agent import on_reaction_removed

    db = _db(tmp_path)
    record_answer(
        db,
        message_ts="6.6",
        channel_id="C1",
        thread_ts=None,
        meta={"author_id": "U_BOT", "model": "m", "tools": [], "latency_ms": 1},
    )
    record_rating(
        db, message_ts="6.6", channel_id="C1", thread_ts=None, user_id="U1", rating=1
    )
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        asyncio.run(
            on_reaction_removed(
                {
                    "reaction": "thumbsup",
                    "user": "U1",
                    "item_user": "U_BOT",
                    "item": {"type": "message", "channel": "C1", "ts": "6.6"},
                },
                AsyncMock(),
            )
        )
        assert db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating") == []
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old


def test_rating_on_a_later_chunk_inherits_answer_metadata(tmp_path):
    db = _db(tmp_path)
    record_answer(
        db,
        message_ts="8.1",
        channel_id="C1",
        thread_ts="1.0",
        meta={"author_id": "B1", "model": "chunk-model", "tools": ["search_slack"], "latency_ms": 10},
    )
    record_rating(
        db, message_ts="8.2", channel_id="C1", thread_ts=None, user_id="U1", rating=-1
    )
    rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating")
    assert rows[0]["model"] == "chunk-model"
    assert rows[0]["thread_ts"] == "1.0"


def test_quality_report_counts_and_formats(tmp_path):
    db = _db(tmp_path)
    for i, (latency, cost) in enumerate([(1000, 0.01), (3000, 0.03), (9000, 0.05)]):
        record_answer(
            db,
            message_ts=f"3.{i}",
            channel_id="C1",
            thread_ts=None,
            meta={
                "author_id": "B1",
                "model": "m",
                "tools": ["search_slack"],
                "latency_ms": latency,
                "cost_usd": cost,
            },
        )
    record_rating(
        db, message_ts="3.0", channel_id="C1", thread_ts=None, user_id="U1", rating=1
    )
    record_rating(
        db, message_ts="3.1", channel_id="C1", thread_ts=None, user_id="U2", rating=-1
    )
    text = format_quality(db, days=7)
    assert "3* answers" in text
    assert "2* ratings" in text
    assert "50%* positive" in text
    assert "p50" in text and "p95" in text
    assert "search_slack" in text
    assert "$0.09" in text


def test_quality_report_empty(tmp_path):
    db = _db(tmp_path)
    text = format_quality(db, days=7)
    assert "no answers or ratings yet" in text


def test_quality_command_is_admin_only(tmp_path):
    from bot.features.feedback import cmd_quality

    db = _db(tmp_path)
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        asyncio.run(cmd_quality(AsyncMock(), {
            "user_id": "U1", "channel_id": "C1", "text": "7d",
        }, client))
        client.chat_postEphemeral.assert_awaited_once()
        text = client.chat_postEphemeral.await_args.kwargs["text"]
        assert "only the owner/admin" in text

        client.reset_mock()
        asyncio.run(cmd_quality(AsyncMock(), {
            "user_id": "U_ADMIN", "channel_id": "C1", "text": "7d",
        }, client))
        text = client.chat_postEphemeral.await_args.kwargs["text"]
        assert "answer quality" in text
    finally:
        runtime.db, runtime.settings = old_db, old_settings


def test_rating_reaction_only_on_bot_messages(tmp_path):
    from bot.features.agent import on_reaction_added

    db = _db(tmp_path)
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.ai_allow_admins = True
    old = (runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id)
    runtime.db, runtime.settings = db, settings
    runtime.bot_user_id, runtime.user_id = "U_BOT", "U_BOI"
    try:
        event = {
            "reaction": "thumbsup",
            "user": "U1",
            "item_user": "U_BOT",
            "item": {"type": "message", "channel": "C1", "ts": "4.4"},
        }
        asyncio.run(on_reaction_added(event, AsyncMock()))
        rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating")
        assert len(rows) == 1
        assert rows[0]["rating"] == 1

        event["item_user"] = "U_HUMAN"
        asyncio.run(on_reaction_added(event, AsyncMock()))
        rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="rating")
        assert len(rows) == 1
    finally:
        runtime.db, runtime.settings, runtime.bot_user_id, runtime.user_id = old


def test_submit_feedback_tool(tmp_path):
    from bot.ai.tools import Toolbox, ToolContext

    db = _db(tmp_path)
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
        is_dm=True,
        is_owner=True,
        is_admin=True,
        message_ts="5.5",
    )
    result = json.loads(
        asyncio.run(
            box.execute(
                "submit_feedback",
                {"kind": "bug", "body": "it made up a version"},
                ctx,
            )
        )
    )
    assert result["logged"] == "bug"
    rows = db.feedback_rows("2000-01-01T00:00:00+00:00", kind="bug")
    assert rows[0]["body"] == "it made up a version"
    assert rows[0]["message_ts"] == "5.5"


def test_format_quality_escapes_report_bodies(tmp_path):
    from bot.db import Database
    from bot.features.feedback import format_quality

    db = Database(str(tmp_path / "fb.db"))
    db.init()
    db.add_feedback(
        message_ts="0.9", channel_id="C1", thread_ts=None, user_id="U1",
        author_id="U1", rating=1, kind="rating", body="", model="m",
    )
    db.add_feedback(
        message_ts="1.0", channel_id="C1", thread_ts=None, user_id="U1",
        author_id="U1", rating=1, kind="bug",
        body="broken <@U999> <!channel>", model="m",
    )
    out = format_quality(db, days=30)
    assert "<@U999>" not in out
    assert "&lt;@U999&gt;" in out
    assert "<!channel>" not in out


def test_rating_context_escapes_user_body_and_model(tmp_path):
    from bot.db import Database
    from bot.features.feedback import format_quality

    db = Database(str(tmp_path / "fb2.db"))
    db.init()
    db.add_feedback(
        message_ts="2.0", channel_id="C1", thread_ts=None, user_id="U1",
        author_id="U1", rating=-1, kind="rating",
        body="ugh <@U999> <!here>", model="evil<model>", tools='["sandbox"]',
    )
    db.add_feedback(
        message_ts="2.1", channel_id="C1", thread_ts=None, user_id="U2",
        author_id="U2", rating=-1, kind="rating", body="", model="evil<model>", tools='["sandbox"]',
    )
    out = format_quality(db, days=30)
    assert "recent 👎" in out
    assert "<@U999>" not in out
    assert "<!here>" not in out
    assert "&lt;@U999&gt;" in out
    assert "@here" in out  # broadcast disarmed
    assert "evil<model>" not in out
    assert "&lt;model&gt;" in out
