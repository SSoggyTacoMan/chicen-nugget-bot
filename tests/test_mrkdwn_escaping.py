"""Regression tests for the mrkdwn-escaping convention.

User-supplied, config, and external (API/feed) text must reach Slack mrkdwn
only through escape_mrkdwn (mentions/formatting neutralized), inline_code
(backtick spans), or disarm_broadcasts (model output / quoted transcripts).
These tests pin the surfaces that were fixed after an audit sweep.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from bot.features import followup, huddles, news


def test_conversation_lines_escapes_message_text_and_broadcasts():
    class FakeClient:
        async def conversations_replies(self, **kwargs):
            return {
                "messages": [
                    {
                        "user": "U_EVIL",
                        "ts": "1.1",
                        "text": "ping <@U999> and <!channel> *bold* `code`",
                    },
                    {"user": "U_BOI", "ts": "1.2", "text": "hi"},
                ]
            }

    lines, _humans, _last = asyncio.run(
        followup.conversation_lines(
            FakeClient(), "C_HQ", thread_ts="1.1", agent_user_id="U_BOI"
        )
    )
    joined = "\n".join(lines)
    assert "<@U999>" not in joined
    assert "<!channel>" not in joined
    assert "&lt;@U999&gt;" in joined
    assert "&lt;!channel&gt;" in joined  # escaped broadcast is inert
    # the agent's own line stays readable
    assert "you: hi" in lines


def test_conversation_lines_escapes_display_names():
    class FakeClient:
        async def conversations_replies(self, **kwargs):
            return {
                "messages": [
                    {"user": "U_EVIL", "ts": "1.1", "text": "hey <@U999>"},
                    {"user": "U_BOI", "ts": "1.2", "text": "hi"},
                ]
            }

    async def name_of(user_id):
        return "<@U888> evil"

    lines, _humans, _last = asyncio.run(
        followup.conversation_lines(
            FakeClient(),
            "C_HQ",
            thread_ts="1.1",
            agent_user_id="U_BOI",
            name_of=name_of,
        )
    )
    joined = "\n".join(lines)
    assert "<@U888> evil" not in joined
    assert "&lt;@U888&gt; evil" in joined


def test_huddle_transcript_escapes_contents_and_names():
    lines = [
        {
            "user_id": "U1",
            "start_time_ms": 0,
            "contents": "hello <!here> <@U999>",
        }
    ]

    async def fake_user_info(client, user_id):
        return {"profile": {"display_name": "<@U777> alice"}}

    with patch.object(huddles, "user_info", new=fake_user_info):
        text = asyncio.run(huddles.format_transcript(lines, AsyncMock()))
    assert "<!here>" not in text
    assert "<@U999>" not in text
    assert "<@U777>" not in text
    assert "&lt;@U999&gt;" in text
    assert "&lt;!here&gt;" in text
    assert "&lt;@U777&gt; alice" in text


def test_news_line_escapes_feed_title():
    item = {
        "guid": "g1",
        "title": "big news <@U999> <!channel> *wow*",
        "link": "https://news.hackclub.com/post/1",
    }
    line = news._line(item)
    assert "<@U999>" not in line
    assert "<!channel>" not in line
    assert "*wow*" in line  # escape_mrkdwn only neutralizes &<>; * stays literal text
    assert "&lt;@U999&gt;" in line
    assert "&lt;!channel&gt;" in line
    plain = news._line({**item, "link": ""})
    assert plain.startswith("• ")
    assert "&lt;@U999&gt;" in plain


def test_inline_code_defuses_backticks():
    from bot.utils.text import inline_code

    out = inline_code("a`b <@U1> & <!channel>")
    # no raw backtick survives to break out of a code span
    assert "`" not in out
    assert "&lt;@U1&gt;" in out
