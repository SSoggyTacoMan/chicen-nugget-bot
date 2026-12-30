import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import polls
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "polls.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {"is_admin": lambda user: user == "U_ADMIN", "owner_user_id": "U_OWNER"}
    values.update(overrides)
    return SimpleNamespace(**values)


def _poll(db, *, closed=False):
    db.create_poll("abc123", "C1", "lunch?", ["pizza", "tacos"], "U1")
    db.set_poll_message("abc123", "1.2")
    if closed:
        db.close_poll("abc123")
    return db.poll("abc123")


def test_parse_poll_supports_quotes_pipes_and_newlines():
    assert polls._parse_poll('"lunch?" "pizza" "tacos"') == (
        "lunch?",
        ["pizza", "tacos"],
        True,
    )
    assert polls._parse_poll("lunch? | pizza | tacos") == ("lunch?", ["pizza", "tacos"], True)
    assert polls._parse_poll("lunch?\npizza\ntacos") == ("lunch?", ["pizza", "tacos"], True)
    assert polls._parse_poll("too few") is None
    assert polls._parse_poll("") is None

    question, options, anonymous = polls._parse_poll("q | 1 | 2 | 3 | 4 | 5 | 6")
    assert question == "q"
    assert options == ["1", "2", "3", "4", "5", "6"]
    assert anonymous is True


def test_parse_poll_visibility_keyword():
    assert polls._parse_poll('public "lunch?" "pizza" "tacos"') == (
        "lunch?",
        ["pizza", "tacos"],
        False,
    )
    assert polls._parse_poll("public lunch? | pizza | tacos") == (
        "lunch?",
        ["pizza", "tacos"],
        False,
    )
    assert polls._parse_poll("private lunch? | pizza | tacos") == (
        "lunch?",
        ["pizza", "tacos"],
        True,
    )
    assert polls._parse_poll("anonymous lunch? | pizza | tacos") == (
        "lunch?",
        ["pizza", "tacos"],
        True,
    )
    # punctuation after a keyword means it's part of the question
    assert polls._parse_poll("public-health policy? | yes | no") == (
        "public-health policy?",
        ["yes", "no"],
        True,
    )


def test_bar_and_blocks_render_counts_and_buttons():
    assert polls._bar(0, 0) == "░" * 10
    assert polls._bar(1, 2) == "█" * 5 + "░" * 5

    poll = {"id": "abc", "question": "lunch?", "options": ["pizza", "tacos"], "creator": "U1"}
    blocks = polls._blocks(poll, [1, 2], 3)
    assert blocks[0]["text"]["text"] == "*lunch?*"
    assert "pizza: *1* (33%)" in blocks[1]["text"]["text"]
    buttons = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
    assert [button["action_id"] for button in buttons] == [
        "poll_vote_0",
        "poll_vote_1",
        "poll_unvote",
        "poll_close",
    ]
    assert blocks[-1]["elements"][0]["text"] == (
        "`#abc` · private poll by <@U1> · 3 votes · click an option to vote, "
        "click another to change it · creator/admin can press Close poll"
    )

    no_votes = polls._blocks(poll, [], 0)
    action_blocks = [block for block in no_votes if block["type"] == "actions"]
    assert len(action_blocks) == 2  # option row plus close poll
    assert action_blocks[1]["elements"][0]["action_id"] == "poll_close"

    closed = polls._blocks({**poll, "closed": 1}, [1, 2], 3)
    assert "poll closed" in closed[-1]["elements"][0]["text"]
    assert not any(block["type"] == "actions" for block in closed)


def test_public_poll_lists_voters(tmp_path):
    db = _db(tmp_path)
    db.create_poll(
        "abc123", "C1", "lunch?", ["pizza", "tacos"], "U1", anonymous=False
    )
    db.vote_poll("abc123", "U1", 0)
    db.vote_poll("abc123", "U2", 1)
    db.vote_poll("abc123", "U3", 1)
    assert db.poll_voters("abc123") == [["U1"], ["U2", "U3"]]
    assert db.poll("abc123")["anonymous"] == 0

    poll = db.poll("abc123")
    counts, total = db.poll_counts("abc123")
    blocks = polls._blocks(poll, counts, total, db.poll_voters("abc123"))
    text = blocks[1]["text"]["text"]
    assert "<@U1>" in text and "<@U2>" in text and "<@U3>" in text
    assert "public poll" in blocks[-1]["elements"][0]["text"]

    # a private poll never renders names even if voters are passed
    db.create_poll("priv1", "C1", "secret?", ["a", "b"], "U1")
    db.vote_poll("priv1", "U2", 0)
    poll = db.poll("priv1")
    assert poll["anonymous"] == 1
    blocks = polls._blocks(poll, *db.poll_counts("priv1"), db.poll_voters("priv1"))
    assert "<@U2>" not in blocks[1]["text"]["text"]
    assert "private poll" in blocks[-1]["elements"][0]["text"]


def test_public_poll_refresh_shows_voters(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.create_poll(
        "abc123", "C1", "lunch?", ["pizza", "tacos"], "U1", anonymous=False
    )
    db.set_poll_message("abc123", "1.2")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        update = AsyncMock()
        monkeypatch.setattr(polls, "update", update)
        monkeypatch.setattr(polls, "post_ephemeral", AsyncMock())
        asyncio.run(
            polls.on_vote(
                AsyncMock(),
                {
                    "user": {"id": "U2"},
                    "actions": [{"value": "abc123:1"}],
                    "channel": {"id": "C1"},
                },
                SimpleNamespace(),
            )
        )
        assert update.await_count == 1
        blocks = update.await_args.kwargs["blocks"]
        rendered = " ".join(
            block["text"]["text"] for block in blocks if block["type"] == "section"
        )
        assert "<@U2>" in rendered
    finally:
        runtime.db, runtime.settings = old


def test_public_poll_sections_stay_under_slack_limit(tmp_path):
    db = _db(tmp_path)
    options = [f"option {i}" for i in range(10)]
    db.create_poll("abc123", "C1", "pick one", options, "U1", anonymous=False)
    for i in range(200):
        db.vote_poll("abc123", f"U{i:08d}", i % 10)
    poll = db.poll("abc123")
    counts, total = db.poll_counts("abc123")
    blocks = polls._blocks(poll, counts, total, db.poll_voters("abc123"))
    sections = [block for block in blocks if block["type"] == "section"]
    assert len(sections) > 2  # question plus more than one results section
    for block in sections:
        assert len(block["text"]["text"]) <= 3000


def test_cmd_poll_public_flag_stores_public_poll(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value={"ts": "1.2"})
        monkeypatch.setattr(polls, "post", post)
        monkeypatch.setattr(polls, "post_ephemeral", AsyncMock())
        asyncio.run(
            polls.cmd_poll(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "public lunch? | pizza | tacos"},
                SimpleNamespace(),
            )
        )
        row = db._one("SELECT * FROM polls")
        assert row["anonymous"] == 0
        assert "public poll" in str(post.await_args.kwargs["blocks"])
    finally:
        runtime.db, runtime.settings = old


def test_cmd_poll_posts_and_records_the_message(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        post = AsyncMock(return_value={"ts": "1.2"})
        ephemeral = AsyncMock()
        monkeypatch.setattr(polls, "post", post)
        monkeypatch.setattr(polls, "post_ephemeral", ephemeral)
        client = SimpleNamespace()

        asyncio.run(
            polls.cmd_poll(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "lunch? | pizza | tacos"},
                client,
            )
        )
        row = db._one("SELECT * FROM polls")
        assert row["question"] == "lunch?"
        assert row["message_ts"] == "1.2"
        assert post.await_args.kwargs["blocks"]

        post.reset_mock()
        asyncio.run(
            polls.cmd_poll(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "bad"},
                client,
            )
        )
        assert post.await_count == 0
        assert "usage" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_on_vote_ignores_bad_input_and_updates_valid_votes(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _poll(db)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        update = AsyncMock()
        ephemeral = AsyncMock()
        monkeypatch.setattr(polls, "update", update)
        monkeypatch.setattr(polls, "post_ephemeral", ephemeral)
        client = SimpleNamespace()

        async def vote(value, user="U1"):
            await polls.on_vote(
                AsyncMock(),
                {
                    "user": {"id": user},
                    "actions": [{"value": value}],
                    "channel": {"id": "C1"},
                },
                client,
            )

        asyncio.run(vote("missing:1"))
        asyncio.run(vote("abc123:not-a-number"))
        asyncio.run(vote("missing:0"))
        asyncio.run(vote("abc123:9"))
        assert update.await_count == 0

        asyncio.run(vote("abc123:0"))
        assert db.poll_counts("abc123") == ([1, 0], 1)
        assert update.await_count == 1
        assert update.await_args.args[3] == "poll: lunch?"

        # The same user changes their vote.
        asyncio.run(vote("abc123:1"))
        assert db.poll_counts("abc123") == ([0, 1], 1)

        # Banned users cannot vote.
        db.add_ban("U_BANNED")
        asyncio.run(vote("abc123:0", user="U_BANNED"))
        assert db.poll_counts("abc123") == ([0, 1], 1)

        # A closed poll explains itself instead of changing.
        db.close_poll("abc123")
        asyncio.run(vote("abc123:0"))
        assert db.poll_counts("abc123") == ([0, 1], 1)
        assert "closed" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_on_unvote_clears_a_vote(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _poll(db)
    db.vote_poll("abc123", "U1", 0)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        update = AsyncMock()
        monkeypatch.setattr(polls, "update", update)
        asyncio.run(
            polls.on_unvote(
                AsyncMock(),
                {"user": {"id": "U1"}, "actions": [{"value": "abc123"}]},
                SimpleNamespace(),
            )
        )
        assert db.poll_counts("abc123") == ([0, 0], 0)
        assert update.await_count == 1

        update.reset_mock()
        asyncio.run(
            polls.on_unvote(
                AsyncMock(),
                {"user": {"id": "U1"}, "actions": [{"value": "missing"}]},
                SimpleNamespace(),
            )
        )
        assert update.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def test_on_close_checks_permissions_and_closes_poll(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _poll(db)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        update = AsyncMock()
        ephemeral = AsyncMock()
        monkeypatch.setattr(polls, "update", update)
        monkeypatch.setattr(polls, "post_ephemeral", ephemeral)
        client = SimpleNamespace()

        async def click(user):
            await polls.on_close(
                AsyncMock(),
                {
                    "user": {"id": user},
                    "actions": [{"value": "abc123"}],
                    "container": {"channel_id": "C1"},
                },
                client,
            )

        asyncio.run(click("U_RANDOM"))
        assert "only the poll creator" in ephemeral.await_args.args[3]
        assert db.poll("abc123")["closed"] == 0
        assert update.await_count == 0
        note = ephemeral.await_args
        assert note.args[0] is client and note.args[1] == "C1" and note.args[2] == "U_RANDOM"

        asyncio.run(click("U1"))
        assert db.poll("abc123")["closed"] == 1
        assert update.await_count == 1
        assert "closed this poll" in ephemeral.await_args.args[3]
        upd = update.await_args
        assert upd.args[0] is client
        assert upd.args[1] == "C1"
        assert upd.args[2] == "1.2"
        assert upd.kwargs["blocks"]
        assert not any(
            block["type"] == "actions" for block in upd.kwargs["blocks"]
        )
        note = ephemeral.await_args
        assert note.args[0] is client and note.args[1] == "C1" and note.args[2] == "U1"

        update.reset_mock()
        asyncio.run(click("U1"))
        assert "already closed" in ephemeral.await_args.args[3]
        assert update.await_count == 1  # authorized retry repairs the closed card
        assert update.await_args.args[:3] == (client, "C1", "1.2")
    finally:
        runtime.db, runtime.settings = old


def test_pollclose_checks_usage_existence_and_permissions(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _poll(db)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        update = AsyncMock()
        monkeypatch.setattr(polls, "post_ephemeral", ephemeral)
        monkeypatch.setattr(polls, "update", update)

        async def close(text, user="U1"):
            await polls.cmd_pollclose(
                AsyncMock(),
                {"user_id": user, "channel_id": "C1", "text": text},
                SimpleNamespace(),
            )

        asyncio.run(close(""))
        assert "usage" in ephemeral.await_args.args[3]

        asyncio.run(close("nope"))
        assert "no poll" in ephemeral.await_args.args[3]

        asyncio.run(close("abc123", user="U2"))
        assert "only the poll creator" in ephemeral.await_args.args[3]
        assert db.poll("abc123")["closed"] == 0

        asyncio.run(close("#abc123", user="U_ADMIN"))
        assert db.poll("abc123")["closed"] == 1
        assert update.await_count == 1
        assert "closed poll" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_refresh_skips_missing_polls_and_unposted_messages(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _poll(db)
    db.create_poll("nopost", "C1", "later?", ["a", "b"], "U1")
    old = runtime.db
    runtime.db = db
    try:
        update = AsyncMock()
        monkeypatch.setattr(polls, "update", update)
        asyncio.run(polls._refresh(SimpleNamespace(), "missing"))
        asyncio.run(polls._refresh(SimpleNamespace(), "nopost"))
        assert update.await_count == 0
    finally:
        runtime.db = old
