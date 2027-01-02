"""Nugget reacting to the message it is answering with ``[REACT:name]``."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from slack_sdk.errors import SlackApiError

from bot.ai.agent import (
    GENERIC_WORKSPACE_EMOJI,
    STANDARD_REACTIONS,
    reaction_names,
    split_reaction,
)
from tests.test_agent_loop import _agent, _response

ALLOWED = frozenset({"oki", "real", "sob"})


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("[REACT:oki]", ("", "oki")),
        ("np\n[REACT:oki]", ("np", "oki")),
        ("no way [react: :sob: ]", ("no way", "sob")),
        ("`[REACT:real]`", ("", "real")),
        ("[REACT:oki] [REACT:sob] hi", ("hi", "oki")),
        ("[REACT::nope: :sob:]", ("", "sob")),
        # never leaks, even when the name is unknown or missing
        ("hi [REACT:slur]", ("hi", "")),
        ("[REACT]", ("", "")),
        ("how do react hooks work", ("how do react hooks work", "")),
    ],
)
def test_split_reaction(answer, expected):
    assert split_reaction(answer, ALLOWED) == expected


def test_other_workspaces_only_get_standard_emoji():
    assert reaction_names(GENERIC_WORKSPACE_EMOJI) == STANDARD_REACTIONS


def _turn(tmp_path, content, *, trigger="mention", error=None, **kwargs):
    agent = _agent(tmp_path)
    agent.reactions = ALLOWED
    agent.client.reactions_add = AsyncMock(side_effect=error)
    agent.client.conversations_info.return_value = {"channel": {"name": "lounge"}}
    agent.client.users_info.return_value = {"user": {"name": "guest"}}

    async def fake_chat(*_args, **_kwargs):
        return _response(content), "primary"

    agent._chat = fake_chat
    answer = asyncio.run(
        agent.reply(
            **{
                "conversation": "ch:C1:1.1",
                "user_id": "U_GUEST",
                "text": "thanks nugget",
                "channel_id": "C1",
                "thread_ts": "1.1",
                "is_dm": False,
                "trigger": trigger,
                "message_ts": "1.2",
                **kwargs,
            }
        )
    )
    return agent, answer


def test_a_reaction_can_be_the_whole_reply(tmp_path):
    agent, answer = _turn(tmp_path, "[REACT:oki]")
    assert answer == ""
    agent.client.reactions_add.assert_awaited_once_with(
        channel="C1", timestamp="1.2", name="oki"
    )
    assert agent.db.history("ch:C1:1.1", 5)[-1]["text"] == "[REACT:oki]"


def test_words_and_a_reaction_go_together(tmp_path):
    agent, answer = _turn(tmp_path, "no way [REACT:sob]")
    assert answer == "no way"
    agent.client.reactions_add.assert_awaited_once()


def test_a_reaction_that_is_already_there_counts(tmp_path):
    error = SlackApiError("no", {"ok": False, "error": "already_reacted"})
    _, answer = _turn(tmp_path, "[REACT:oki]", error=error)
    assert answer == ""


def test_falls_back_to_the_emoji_when_slack_refuses(tmp_path):
    _, answer = _turn(tmp_path, "[REACT:oki]", error=RuntimeError("missing_scope"))
    assert answer == ":oki:"


def test_unprompted_turns_stay_quiet_when_slack_refuses(tmp_path):
    _, answer = _turn(
        tmp_path, "[REACT:oki]", trigger="ambient", error=RuntimeError("missing_scope")
    )
    assert answer == ""


def test_staying_out_of_it_means_no_reaction_either(tmp_path):
    agent, answer = _turn(tmp_path, "[NO_REPLY] [REACT:oki]", trigger="thread_followup")
    assert answer == ""
    agent.client.reactions_add.assert_not_awaited()


def test_unknown_names_are_never_sent_or_shown(tmp_path):
    agent, answer = _turn(tmp_path, "lol [REACT:slur]")
    assert answer == "lol"
    agent.client.reactions_add.assert_not_awaited()


def test_jobs_do_not_react(tmp_path):
    agent, answer = _turn(tmp_path, "posted it [REACT:oki]", trigger="scheduled")
    assert answer == "posted it"
    agent.client.reactions_add.assert_not_awaited()


def test_private_chats_get_the_emoji_as_text(tmp_path):
    secret = MagicMock()
    secret.history.return_value = []
    agent, answer = _turn(tmp_path, "[REACT:oki]", secret=secret)
    assert answer == ":oki:"
    agent.client.reactions_add.assert_not_awaited()
    assert agent.db.history("ch:C1:1.1", 5) == []
