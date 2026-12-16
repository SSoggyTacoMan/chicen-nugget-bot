import random

from bot.utils.dice import roll
from bot.utils.text import (
    asks_for_silence,
    asks_to_be_left_alone,
    asks_to_come_back,
    chat_chunks,
    chunk_text,
    disarm_broadcasts,
    display_name,
    extract_id,
    format_mrkdwn,
    has_owner_signature,
    incoming_text,
    is_ignored_message,
    strip_mentions,
)


def test_dice_basic():
    result = roll("2d6+3", random.Random(1))
    assert result is not None
    assert len(result.rolls) == 2
    assert all(1 <= value <= 6 for value in result.rolls)
    assert result.total == sum(result.rolls) + 3


def test_dice_negative_modifier():
    result = roll("4d8-1", random.Random(1))
    assert result is not None
    assert result.modifier == -1
    assert result.total == sum(result.rolls) - 1


def test_coin_is_d2():
    result = roll("coin", random.Random(1))
    assert result is not None
    assert result.sides == 2


def test_invalid_dice():
    assert roll("hello") is None
    assert roll("0d6") is None
    assert roll("d1") is None
    assert roll("100d6") is None


def test_chunk_short():
    assert chunk_text("hello") == ["hello"]


def test_chunk_long():
    text = "word " * 2000
    chunks = chunk_text(text, limit=100)
    assert len(chunks) > 1
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert " ".join(chunks).split() == text.split()


def test_chunk_text_hard_cuts_a_giant_word():
    # No spaces anywhere: the splitter must fall back to a hard cut at the
    # limit instead of looping forever, and must not lose any characters.
    text = "x" * 250
    chunks = chunk_text(text, limit=100)
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert "".join(chunks) == text


def test_chunk_text_empty_and_whitespace():
    assert chunk_text("") == []
    assert chunk_text("   \n  ") == []
    assert chat_chunks("") == []
    assert chat_chunks(None) == []


def test_strip_mentions_and_disarm_broadcasts():
    assert strip_mentions("hey <@U123> and <@U456|bob>") == "hey  and"
    assert strip_mentions("<@U123> hi") == "hi"
    assert strip_mentions(None) == ""
    assert disarm_broadcasts("hey <!channel> and <!here> <!subteam^S123>") == (
        "hey @channel and @here @subteam^S123"
    )
    assert disarm_broadcasts("<!everyone|all>") == "@everyone"


def test_display_name_fallbacks():
    assert display_name(None) == "someone"
    assert display_name({}) == "someone"
    assert display_name({"profile": {"display_name": "boi"}}) == "boi"
    assert display_name({"profile": {}, "real_name": "Boi Bot"}) == "Boi Bot"
    assert display_name({"profile": {}, "real_name": "", "name": "boi"}) == "boi"
    assert display_name({"profile": {}, "id": "U1"}) == "U1"


def test_extract_id_other_prefixes_and_junk():
    assert extract_id("<#C123>", "#") == "C123"
    assert extract_id("<T123>", "T") == "T123"
    assert extract_id("T123", "T") == "T123"
    assert extract_id("<S123>", "S") == "S123"
    assert extract_id("", "@") is None
    assert extract_id(None, "@") is None
    assert extract_id("<@U123>", "T") is None


def test_format_mrkdwn_empty():
    assert format_mrkdwn("") == ""
    assert format_mrkdwn(None) == ""


def test_format_mrkdwn():
    sample = (
        "## Title\n"
        "Here is **bold**, ***bold italic***, and ~~strikethrough~~.\n"
        "Check [our docs](https://example.com/docs) — now!\n"
        "Inline `**keep literal**` and:\n"
        "```python\ndef test(**kwargs):\n    # **keep comment**\n    return 1\n```\n"
    )
    res = format_mrkdwn(sample)
    assert "*Title*" in res
    assert "##" not in res
    assert "*bold*" in res
    assert "**bold**" not in res
    assert "*_bold italic_*" in res
    assert "~strikethrough~" in res
    assert "~~" not in res
    assert "<https://example.com/docs|our docs>" in res
    assert "[our docs]" not in res
    assert " - now!" in res
    assert "—" not in res
    assert "`**keep literal**`" in res
    assert "def test(**kwargs):" in res
    assert "# **keep comment**" in res
    assert "```python" not in res
    assert "```\ndef test(**kwargs):" in res


def test_format_mrkdwn_unwraps_emoji_only_inline_code():
    assert format_mrkdwn("blamed for it `:sk:`") == "blamed for it :sk:"
    assert format_mrkdwn("the answer is `:yay:`") == "the answer is :yay:"
    # Real inline code and fenced blocks stay untouched.
    assert format_mrkdwn("use `reqwest`") == "use `reqwest`"
    assert format_mrkdwn("```\n:sk:\n```") == "```\n:sk:\n```"


def test_format_mrkdwn_closes_dangling_fences():
    truncated = "```toml\n[package]\nname = \"spotifast\""
    res = format_mrkdwn(truncated)
    assert "```toml" not in res
    assert res.startswith("```\n")
    assert res.endswith("\n```")

    dangling_inline = "use `reqwest"
    assert format_mrkdwn(dangling_inline) == "use `reqwest`"


def test_extract_id():
    assert extract_id("<@U0OWNER01|owner>", "@") == "U0OWNER01"
    assert extract_id("<@U0OWNER01>", "@") == "U0OWNER01"
    assert extract_id("@U0OWNER01", "@") == "U0OWNER01"
    assert extract_id("U0OWNER01", "@") == "U0OWNER01"
    assert extract_id("<@U0OWNER01|owner>", "U") == "U0OWNER01"
    assert extract_id("W0123456789", "@") == "W0123456789"
    assert extract_id("<#C0C83BAUZCK|general>", "#") == "C0C83BAUZCK"
    assert extract_id("C0C83BAUZCK", "#") == "C0C83BAUZCK"
    assert extract_id("G0C83BAUZCK", "#") == "G0C83BAUZCK"
    assert extract_id("owner", "@") is None
    assert extract_id("general", "#") is None
    assert extract_id("#general", "#") is None
    assert extract_id("wendy", "@") is None
    assert extract_id("@wendy", "@") is None
    assert extract_id("ubuntu", "@") is None
    assert extract_id("charles", "#") is None


def test_owner_signature_detection():
    assert has_owner_signature("test test\n\n_Sent by <@U0BOT0001>_")
    assert has_owner_signature("Sent by <@U0BOI0001>")
    assert not has_owner_signature("regular message")
    assert not has_owner_signature("")


def test_incoming_text_keeps_mentions_readable():
    raw = "i have <@U0BOI0001> and <@U0BOT0001>, cc <@U0ALICE>"
    cleaned = incoming_text(
        raw, bot_user_id="U0BOT0001", assistant_user_id="U0BOI0001"
    )
    assert cleaned == "i have @boi and @nugget, cc <@U0ALICE>"
    assert "cut off" not in cleaned


def test_asks_for_silence():
    assert asks_for_silence("pls dont respond to this chicken")
    assert asks_for_silence("please don't reply")
    assert asks_for_silence("don't answer this")
    assert asks_for_silence("shut up")
    assert asks_for_silence("can you not")
    assert asks_for_silence("chicen nobody asked u shi")
    assert asks_for_silence("stop replying")
    assert asks_for_silence("why are u responding")
    assert not asks_for_silence("i dont respond to spam")
    assert not asks_for_silence("the api is down")


def test_is_ignored_message():
    assert is_ignored_message("# nugget stay out of this")
    assert is_ignored_message("  # manual opt out")
    assert not is_ignored_message("what does # mean in markdown")
    assert not is_ignored_message("#nospace")


def test_standing_silence_is_durable():
    assert asks_to_be_left_alone("leave me alone")
    assert asks_to_be_left_alone("please leave me be")
    assert asks_to_be_left_alone("dont talk to me again")
    assert asks_to_be_left_alone("stop messaging me")
    assert asks_to_be_left_alone("stop replying to me")
    assert asks_to_be_left_alone("i don't want you to reply to me")
    # one-off grumbles still belong to the turn, not a permanent opt-out
    assert not asks_to_be_left_alone("shut up lol")
    assert not asks_to_be_left_alone("stop replying to that thread")
    assert not asks_to_be_left_alone("the api is down")


def test_come_back_is_explicit():
    assert asks_to_come_back("unmute")
    assert asks_to_come_back("ok come back")
    assert asks_to_come_back("you can talk to me again")
    assert not asks_to_come_back("you never come back with my coffee")


def test_chat_chunks_splits_paragraphs_and_keeps_code_together():
    text = "first paragraph\n\nsecond paragraph\n\n```python\na = 1\n\nb = 2\n```\n\nlast"
    chunks = chat_chunks(text, max_fragments=4, soft_limit=0)
    assert chunks == [
        "first paragraph",
        "second paragraph",
        "```python\na = 1\n\nb = 2\n```",
        "last",
    ]


def test_chat_chunks_keeps_short_multiparagraph_replies_together():
    text = "first paragraph\n\nsecond paragraph\n\nthird paragraph"
    assert chat_chunks(text, max_fragments=4) == [text]


def test_chat_chunks_defaults_to_two_fragments_for_long_replies():
    text = "\n\n".join(["word " * 80 for _ in range(4)])
    chunks = chat_chunks(text)
    assert len(chunks) == 2


def test_chat_chunks_combines_overflow_into_last_fragment():
    text = "\n\n".join(f"paragraph {i}" for i in range(8))
    chunks = chat_chunks(text, max_fragments=3, soft_limit=0)
    assert len(chunks) == 3
    assert chunks[0] == "paragraph 0"
    assert chunks[1] == "paragraph 1"
    assert "paragraph 7" in chunks[2]


def test_inline_code_defuses_backticks_and_mentions():
    from bot.utils.text import inline_code

    nasty = "x` <@U999> & <https://evil.example|pwn>"
    out = inline_code(nasty)
    assert "`" not in out
    assert "<@U999>" not in out
    assert "&lt;@U999&gt;" in out
    assert "&amp;" in out
    assert inline_code("") == ""


def test_task_add_echo_escapes_title():
    """A task title with a backtick + mention must not ping when echoed."""
    import asyncio
    from unittest.mock import AsyncMock

    from bot.db import Database
    from bot.features import commands
    from bot.runtime import runtime

    db = Database(":memory:")
    db.init()
    old = (runtime.db, runtime.settings)
    runtime.db = db
    runtime.settings = type(
        "S",
        (),
        {
            "owner_user_id": "U_OWNER",
            "is_admin": lambda self, u: u == "U_OWNER",
            "is_moderator": lambda self, u: False,
            "max_tasks_per_user": 200,
        },
    )()
    posted = []

    async def fake_say(client, command, text, **kw):
        posted.append(text)

    try:
        monkeypatch_target = commands._say
        commands._say = fake_say
        asyncio.run(
            commands.cmd_todo(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U_OWNER", "text": "x` <@U999>"},
                AsyncMock(),
            )
        )
    finally:
        commands._say = monkeypatch_target
        runtime.db, runtime.settings = old
    assert posted
    assert "<@U999>" not in posted[-1]
    assert "&lt;@U999&gt;" in posted[-1]
    assert "`x" not in posted[-1].split("added task")[-1]


def test_chunk_text_invariants_never_over_limit_and_preserve_content():
    from bot.utils.text import MAX_SLACK_TEXT, chat_chunks, chunk_text

    cases = [
        "",
        "a" * 10000,
        "word " * 3000,
        "```py\n" + "x" * 9000,
        "line\n" * 3000,
        "\n\n".join(f"paragraph {i} " + "word " * 50 for i in range(50)),
        "a" * (MAX_SLACK_TEXT - 1),
        "a" * MAX_SLACK_TEXT,
        "a" * (MAX_SLACK_TEXT + 1),
    ]
    for text in cases:
        for limit in (MAX_SLACK_TEXT, 3900, 100):
            chunks = chunk_text(text, limit)
            assert all(len(c) <= limit for c in chunks)
            if text.strip():
                assert "".join(chunks).split() == text.split()
            frags = chat_chunks(text, max_fragments=2, limit=limit)
            assert all(len(f) <= limit for f in frags)


def test_redact_error_strips_key_shaped_tokens():
    from bot.utils.text import redact_error

    assert redact_error("boom: sk-abcdefgh12345678") == "boom: [redacted]"
    assert "[redacted]" in redact_error("Authorization: Bearer abcdef123456")
    assert "[redacted]" in redact_error(f"failed with {('x' * 40)}")
    assert redact_error("plain failure") == "plain failure"
    # collapses whitespace/newlines and caps length
    long = redact_error("line1\nline2 " + "y" * 500, 100)
    assert "\n" not in long and len(long) <= 100


def test_logging_filter_redacts_key_shaped_tokens(tmp_path):
    import logging

    from bot.logging_setup import _RedactSecretsFilter

    record = logging.LogRecord(
        "t", logging.WARNING, __file__, 1, "token xoxb-abcdefgh12345 leaked", (), None
    )
    assert _RedactSecretsFilter().filter(record) is True
    assert "xoxb-abcdefgh12345" not in record.getMessage()
    assert "[redacted]" in record.getMessage()
    assert record.args == ()

    # normal messages pass through untouched
    record2 = logging.LogRecord("t", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    _RedactSecretsFilter().filter(record2)
    assert record2.getMessage() == "hello world"


def test_format_mrkdwn_keeps_live_mentions_and_disarms_broadcasts_and_odd_schemes():
    res = format_mrkdwn("ping <@U123> in <#C456> via <!channel> and <javascript:alert(1)>")
    assert "<@U123>" in res  # real user mentions must render as pings
    assert "<#C456>" in res  # channel mentions render too
    assert "@channel" in res  # broadcasts render as a harmless name, never a ping
    assert "<!channel>" not in res
    assert "&lt;javascript:alert(1)&gt;" in res
    # display labels on real mentions are valid Slack mrkdwn
    assert "<@U123|alice>" in format_mrkdwn("hi <@U123|alice>")
    # malformed/unknown mention shapes stay inert
    assert "&lt;@not-a-user&gt;" in format_mrkdwn("bad <@not-a-user>")
    # web links survive
    assert "<https://example.com|x>" in format_mrkdwn("see <https://example.com|x>")
    assert "<mailto:a@b.c>" in format_mrkdwn("mail <mailto:a@b.c>")
    # code spans render literally, so entities inside stay untouched
    assert "`<@U123>`" in format_mrkdwn("run `<@U123>`")
    # markdown links still convert
    assert "<https://a.b|site>" in format_mrkdwn("[site](https://a.b)")


def test_disarm_mentions_still_neutralizes_untrusted_text():
    from bot.utils.text import disarm_mentions

    out = disarm_mentions("ping <@U123> in <#C456> via <!channel>")
    assert "<@U123>" not in out and "&lt;@U123&gt;" in out
    assert "<#C456>" not in out and "&lt;#C456&gt;" in out
    assert "<!channel>" not in out


def test_chunk_text_never_cuts_inside_an_inline_code_span():
    from bot.utils.text import chunk_text

    # a mention inside a code span is intentional literal text; splitting there
    # would move it into plain prose of another chunk
    body = "a" * 3800 + " `<@U999>` " + "b" * 3800
    chunks = chunk_text(body, limit=3900)
    assert sum(len(c) for c in chunks) >= len(body.strip())
    for chunk in chunks:
        # every chunk must have balanced backticks
        assert chunk.count("`") % 2 == 0, chunk[:80]


def test_disarm_mentions_can_strip_links_but_keeps_label():
    from bot.utils.text import disarm_mentions

    assert "<https://x.example|click>" in disarm_mentions("see <https://x.example|click>")
    out = disarm_mentions("see <https://x.example|click> and <https://y.example>", keep_links=False)
    assert "click" in out and "https://y.example" in out
    assert "<https://" not in out
