"""Nugget reacting to the message it is answering with ``[REACT:name]``."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from slack_sdk.errors import SlackApiError

from bot import user_gateway
from bot.ai.agent import (
    GENERIC_WORKSPACE_EMOJI,
    NO_REPLY,
    STANDARD_REACTIONS,
    reaction_names,
    split_reaction,
)
from bot.db import Database
from bot.features import agent as agent_features
from bot.runtime import runtime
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


@pytest.mark.parametrize("trigger", ["thread_followup", "mention", "named", "dm"])
def test_staying_out_of_it_means_no_reaction_either(tmp_path, trigger):
    meta = {}
    agent, answer = _turn(tmp_path, "[NO_REPLY] [REACT:oki]", trigger=trigger, meta=meta)
    assert answer in {"", NO_REPLY}
    assert "reaction" not in meta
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


# What the callers do with a reaction-only reply. The agent returns "" for both a
# reaction and silence, so they have to read meta["reaction"].


def _reacting_agent(reaction):
    async def reply(*_args, meta=None, **_kwargs):
        if reaction:
            meta["reaction"] = reaction
        return ""

    return MagicMock(reply=AsyncMock(side_effect=reply))


@pytest.fixture
def room(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "room.db"))
    db.init()
    settings = MagicMock(
        ai_enabled=True, owner_user_id="U_OWNER", dm_chats=True, dm_thread_minutes=5,
        dm_chat_max=50, secret_chats=False, slack_bot_token="xoxb-test",
        bot_name="nugget", ai_thread_cooldown=120,
    )
    monkeypatch.setattr(runtime, "db", db)
    monkeypatch.setattr(runtime, "settings", settings)
    monkeypatch.setattr(runtime, "bot_user_id", "U_BOT")
    monkeypatch.setattr(runtime, "user_client", None)
    for name in ("fetch_slack_images", "transcribe_slack_audio"):
        monkeypatch.setattr(agent_features, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(user_gateway, "fetch_slack_images", AsyncMock(return_value=[]))
    user_gateway._last_thread.clear()
    yield db
    user_gateway._last_thread.clear()
    db.close()


@pytest.mark.parametrize(
    ("reaction", "answered", "eyes_removed"),
    [("oki", True, True), ("eyes", True, False), ("", False, True)],
)
def test_channel_counts_a_reaction_as_an_answer(
    room, monkeypatch, reaction, answered, eyes_removed
):
    monkeypatch.setattr(runtime, "agent", _reacting_agent(reaction))
    client = AsyncMock()
    posted = asyncio.run(
        agent_features._handle_channel(
            {"channel": "C1", "user": "U1", "ts": "1.0"},
            client,
            text="thanks nugget",
            trigger="mention",
        )
    )
    runtime.agent.reply.assert_awaited_once()
    assert posted is answered
    assert bool(room.is_thread("C1", "1.0", owner="bot")) is answered
    assert client.reactions_remove.await_count == int(eyes_removed)
    client.chat_postMessage.assert_not_awaited()


@pytest.mark.parametrize(("reaction", "eyes_removed"), [("oki", True), ("eyes", False)])
def test_dm_keeps_eyes_only_when_it_is_the_reply(room, monkeypatch, reaction, eyes_removed):
    monkeypatch.setattr(runtime, "agent", _reacting_agent(reaction))
    client = AsyncMock()
    event = {"channel": "D1", "user": "U_OWNER", "text": "thanks", "ts": "10.0"}
    asyncio.run(agent_features._handle_dm(event, client))
    runtime.agent.reply.assert_awaited_once()
    assert client.reactions_remove.await_count == int(eyes_removed)
    client.chat_postMessage.assert_not_awaited()


@pytest.mark.parametrize(
    ("reaction", "answered", "eyes_removed"),
    [("oki", True, True), ("eyes", True, False), ("", False, True)],
)
def test_boi_followup_counts_a_reaction_as_an_answer(
    room, monkeypatch, reaction, answered, eyes_removed
):
    room.mark_thread("C1", "500.0", owner="user")
    monkeypatch.setattr(runtime, "agent", _reacting_agent(reaction))
    client = AsyncMock()
    client.conversations_replies = AsyncMock(
        return_value={
            "messages": [
                {"user": "U_ALT", "text": "whats the error", "ts": "500.0"},
                {"user": "U_OWNER", "text": "can you check this build error", "ts": "500.2"},
            ]
        }
    )
    gateway = user_gateway.UserGateway(
        token="xoxc-test", cookie="xoxd-test", user_id="U_ALT", user_client=client
    )
    asyncio.run(
        gateway._handle_event(
            {
                "type": "message",
                "channel": "C1",
                "user": "U_OWNER",
                "text": "can you check this build error",
                "ts": "500.2",
                "thread_ts": "500.0",
            }
        )
    )
    runtime.agent.reply.assert_awaited_once()
    assert (("C1", "500.0") in user_gateway._last_thread) is answered
    assert client.reactions_remove.await_count == int(eyes_removed)
    client.chat_postMessage.assert_not_awaited()
