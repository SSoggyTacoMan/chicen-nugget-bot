from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from bot.ai.agent import (
    MAX_OWNER_TOOL_ROUNDS,
    PUBLIC_VETO_DM_REPLY,
    PUBLIC_VETO_REPLY,
    Agent,
    looks_like_pseudo_tool_call,
    tool_call_signature,
)
from bot.db import Database


def _settings():
    settings = MagicMock()
    settings.bot_name = "nugget"
    settings.ai_enabled = True
    settings.ai_api_key = "test-key"
    settings.ai_base_url = "https://ai.hackclub.com/proxy/v1"
    settings.ai_model = "test-model"
    settings.ai_fallback_model = ""
    settings.ai_assistant_model = "assistant-model"
    settings.ai_assistant_fallback_model = ""
    settings.ai_gate_model = "test-gate"
    settings.ai_max_context_chars = 1000
    settings.ai_history_limit = 5
    settings.owner_user_id = "U_OWNER"
    settings.repo_url = "https://github.com/repo"
    settings.thread_summary_max_messages = 2000
    settings.thread_summary_allowed.return_value = False
    settings.is_admin.return_value = False
    settings.is_moderator.return_value = False
    return settings


def _agent(tmp_path):
    db = Database(str(tmp_path / "loop.db"))
    db.init()
    return Agent(
        _settings(), db, client=AsyncMock(), user_client=None, bot_user_id="U_BOT"
    )


def _response(content="", tool_calls=None):
    res = MagicMock()
    choice = MagicMock()
    choice.message.content = content
    choice.message.tool_calls = tool_calls or []
    res.choices = [choice]
    res.usage = None
    return res


def _tool_call(name, arguments, call_id="call_1"):
    call = MagicMock()
    call.id = call_id
    call.function.name = name
    call.function.arguments = arguments
    return call


def _reply(agent):
    return asyncio.run(
        agent.reply(
            conversation="dm:U_OWNER",
            user_id="U_OWNER",
            text="is confession 42253 in #confessions yet",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
        )
    )


def test_workspace_questions_never_use_the_tools_off_fast_path(tmp_path):
    agent = _agent(tmp_path)
    # These need a tool. Running them on the fast path (tools off) is what made
    # the bot narrate "calls search_slack" instead of searching.
    assert not agent._simple_chat("is confession 42253 in #confessions yet")
    assert not agent._simple_chat("is 42253 posted yet")
    assert not agent._simple_chat("tldr")
    assert not agent._simple_chat("did anyone figure out the deploy")
    # Real small talk still gets the cheap path.
    assert agent._simple_chat("hey, what's up?")
    assert agent._simple_chat("who are you?")
    assert agent._simple_chat("thanks!")
    assert agent._simple_chat("i got the internship")


def test_pseudo_tool_call_detection():
    names = frozenset({"search_slack", "summarize_thread"})
    assert looks_like_pseudo_tool_call("(calls search_slack for 42253)", names)
    assert looks_like_pseudo_tool_call("i'll rerun summarize_thread now", names)
    assert looks_like_pseudo_tool_call("i'll rerun it and check the channel", frozenset())
    assert looks_like_pseudo_tool_call(
        "i don't have a result from that search yet", frozenset()
    )
    assert not looks_like_pseudo_tool_call("i searched slack already", names)
    assert not looks_like_pseudo_tool_call("calls someone else", names)
    assert not looks_like_pseudo_tool_call("", names)


def test_tool_call_signature_is_order_independent():
    one = tool_call_signature("search_slack", '{"query": "42253", "count": 5}')
    two = tool_call_signature("search_slack", '{"count": 5, "query": "42253"}')
    assert one == two
    assert tool_call_signature("search_slack", "{bad") != tool_call_signature(
        "search_slack", "{}"
    )


def test_repeated_tool_call_forces_a_real_answer(tmp_path):
    agent = _agent(tmp_path)
    agent.toolbox.execute = AsyncMock(return_value="no slack results for '42253'")
    seen = {"rounds": 0}

    async def fake_chat(messages, *args, **kwargs):
        seen["rounds"] += 1
        if kwargs.get("tools") is False:
            return _response("nothing matching 42253 in #confessions."), "primary"
        call = _tool_call(
            "search_slack",
            '{"query": "42253", "channel": "#confessions"}',
            call_id=f"call_{seen['rounds']}",
        )
        return _response("", [call]), "primary"

    agent._chat = fake_chat
    answer = _reply(agent)

    assert answer == "nothing matching 42253 in #confessions."
    assert "stuck in a tool loop" not in answer
    assert agent.toolbox.execute.await_count == 2
    # two executions, one repeat-detection round, then the tools-off answer
    assert seen["rounds"] == 4


def test_tool_budget_exhaustion_still_answers(tmp_path):
    agent = _agent(tmp_path)
    agent.toolbox.execute = AsyncMock(return_value="still nothing")
    seen = {"rounds": 0}

    async def fake_chat(messages, *args, **kwargs):
        seen["rounds"] += 1
        if kwargs.get("tools") is False:
            return _response("here is what i found."), "primary"
        call = _tool_call(
            "search_slack",
            f'{{"query": "q{seen["rounds"]}"}}',
            call_id=f"call_{seen['rounds']}",
        )
        return _response("", [call]), "primary"

    agent._chat = fake_chat
    answer = _reply(agent)

    assert answer == "here is what i found."
    # the test turn is the owner's, which gets the longer owner budget
    assert agent.toolbox.execute.await_count == MAX_OWNER_TOOL_ROUNDS
    assert seen["rounds"] == MAX_OWNER_TOOL_ROUNDS + 1


def test_final_answer_progress_does_not_start_a_message(tmp_path):
    agent = _agent(tmp_path)
    progress = MagicMock()
    progress.step = AsyncMock()

    asyncio.run(agent._progress_step(progress, "final_answer"))

    progress.step.assert_awaited_once_with("putting it together", final=True)


def test_fast_path_turns_tools_on_after_a_narrated_call(tmp_path):
    db = Database(str(tmp_path / "fast.db"))
    db.init()
    user_client = MagicMock()
    agent = Agent(
        _settings(), db, client=user_client, user_client=user_client, bot_user_id="U_BOT"
    )
    agent.toolbox.execute = AsyncMock()
    flags = []

    async def fake_chat(messages, *args, **kwargs):
        flags.append(kwargs.get("tools"))
        if len(flags) == 1:
            return _response("(calls search_slack for 42253)"), "primary"
        return _response("nothing matching 42253."), "primary"

    agent._chat = fake_chat
    answer = asyncio.run(
        agent.reply(
            conversation="dm:U_OWNER",
            user_id="U_OWNER",
            text="and?",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
            client=user_client,
        )
    )

    assert answer == "nothing matching 42253."
    # First round is the cheap tools-off path; the retry must have tools.
    assert flags == [False, True]
    agent.toolbox.execute.assert_not_awaited()


def test_narrated_tool_call_is_nudged_not_sent(tmp_path):
    agent = _agent(tmp_path)
    agent.toolbox.execute = AsyncMock()
    seen = {"rounds": 0}

    async def fake_chat(messages, *args, **kwargs):
        seen["rounds"] += 1
        if seen["rounds"] == 1:
            return (
                _response('(calls search_slack for "42253" in #confessions)'),
                "primary",
            )
        return _response("nothing matching 42253 in #confessions."), "primary"

    agent._chat = fake_chat
    answer = _reply(agent)

    assert answer == "nothing matching 42253 in #confessions."
    assert seen["rounds"] == 2
    agent.toolbox.execute.assert_not_awaited()


def test_dm_never_stays_silent_when_the_model_blanks(tmp_path):
    agent = _agent(tmp_path)

    async def fake_chat(messages, *args, **kwargs):
        return _response(""), "primary"

    agent._chat = fake_chat
    answer = asyncio.run(
        agent.reply(
            conversation="dm:U1",
            user_id="U1",
            text="hello",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
        )
    )
    assert answer
    assert answer not in {"[NO_REPLY]", "NO_REPLY"}


def test_public_veto_explains_instead_of_going_silent(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )

    async def fake_chat(messages, *args, **kwargs):
        return (
            _response("boi and i share my sqlite db and two tokens."),
            "primary",
        )

    agent._chat = fake_chat
    answer = asyncio.run(
        agent.reply(
            conversation="ch:C1:1.0",
            user_id="U1",
            text="chicen explain ur self pls",
            channel_id="C1",
            thread_ts=None,
            is_dm=False,
            trigger="mention",
            public_veto=True,
        )
    )
    assert answer == PUBLIC_VETO_REPLY


def test_public_veto_still_stays_quiet_for_unprompted_turns(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )

    async def fake_chat(messages, *args, **kwargs):
        return (_response("boi and i share my sqlite db and two tokens."), "primary")

    agent._chat = fake_chat
    answer = asyncio.run(
        agent.reply(
            conversation="ch:C1:1.0",
            user_id="U1",
            text="i lowk accidentally split the bots somehow",
            channel_id="C1",
            thread_ts="1.0",
            is_dm=False,
            trigger="thread_followup",
            public_veto=True,
        )
    )
    assert answer == ""


def _public_turn(agent, user_id="U1"):
    return asyncio.run(
        agent.reply(
            conversation="ch:C1:1.0",
            user_id=user_id,
            text="how do i get claude code on my nokia",
            channel_id="C1",
            thread_ts=None,
            is_dm=False,
            trigger="mention",
            public_veto=True,
        )
    )


def test_public_veto_rewrites_before_giving_up(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    replies = iter(
        [
            "you'd do it like i do: my .env holds the anthropic key",
            "run claude code on a real box and ssh in from the phone",
        ]
    )
    seen = []

    async def fake_chat(messages, *args, **kwargs):
        seen.append(messages)
        return _response(next(replies)), "primary"

    agent._chat = fake_chat
    answer = _public_turn(agent)
    assert answer == "run claude code on a real box and ssh in from the phone"
    # The retry saw the rejected answer and was told what tripped it.
    assert "my .env" in seen[-1][-1]["content"]
    agent.client.chat_postMessage.assert_not_called()


def test_public_veto_dms_the_owner_the_full_answer(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    agent.client.conversations_open.return_value = {"channel": {"id": "D_OWNER"}}
    replies = iter(["my vps keeps the token in my .env", "[NO_REPLY]"])

    async def fake_chat(messages, *args, **kwargs):
        return _response(next(replies)), "primary"

    agent._chat = fake_chat
    answer = _public_turn(agent, user_id="U_OWNER")
    assert answer == PUBLIC_VETO_DM_REPLY
    sent = agent.client.chat_postMessage.await_args.kwargs
    assert sent["channel"] == "D_OWNER"
    assert "my vps keeps the token" in sent["text"]
    assert "<#C1>" in sent["text"]


def test_public_veto_dm_chunks_a_long_answer(tmp_path, monkeypatch):
    from bot.utils.text import MAX_SLACK_TEXT

    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    agent.client.conversations_open.return_value = {"channel": {"id": "D_OWNER"}}
    long_answer = "my vps keeps the token in my .env. " + "word " * 2000
    replies = iter([long_answer, "[NO_REPLY]"])

    async def fake_chat(messages, *args, **kwargs):
        return _response(next(replies)), "primary"

    agent._chat = fake_chat
    answer = _public_turn(agent, user_id="U_OWNER")
    assert answer == PUBLIC_VETO_DM_REPLY
    calls = agent.client.chat_postMessage.await_args_list
    assert len(calls) > 1
    assert all(len(c.kwargs["text"]) <= MAX_SLACK_TEXT for c in calls)
    assert calls[0].kwargs["text"].startswith("(1/")


def test_public_veto_never_dms_a_guest(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )

    async def fake_chat(messages, *args, **kwargs):
        return _response("my vps keeps the token in my .env"), "primary"

    agent._chat = fake_chat
    assert _public_turn(agent) == PUBLIC_VETO_REPLY
    agent.client.chat_postMessage.assert_not_called()


def test_system_prompt_is_identical_between_turns(tmp_path, monkeypatch):
    """The big prompt must not change per turn, or the prompt cache never hits."""
    import bot.ai.agent as agent_module

    agent = _agent(tmp_path)
    seen = []

    async def fake_chat(messages, *args, **kwargs):
        seen.append([m["content"] for m in messages if m.get("role") == "system"])
        return _response("ok"), "primary"

    agent._chat = fake_chat
    clock = iter(["Wednesday 02 December 2026, 20:40 UTC", "Wednesday 02 December 2026, 20:41 UTC"])
    monkeypatch.setattr(agent_module, "format_now", lambda settings: next(clock))
    _reply(agent)
    _reply(agent)
    assert seen[0][0] == seen[1][0]
    assert "20:40" in seen[0][1] and "20:41" in seen[1][1]
    assert "20:4" not in seen[0][0]


def test_near_misses_of_the_silence_token_stay_silent():
    from bot.ai.agent import NO_REPLY, normalize_no_reply

    for text in ("[NO_REPLY]", "NO_REPLY", "`[NO_REPLY]`", "[NO_REPLY].", "[no_reply]\n\n(not for me)", '"[NO_REPLY]"'):
        assert normalize_no_reply(text) == NO_REPLY, text
    assert normalize_no_reply("sure, done\n[NO_REPLY]") == "sure, done"
    # talking about the token is a normal sentence
    kept = "i send `[NO_REPLY]` when a message isn't for me"
    assert normalize_no_reply(kept) == kept
    assert normalize_no_reply("") == ""


def _failing_turn(tmp_path, monkeypatch, exc, *, user_id="U1", trigger="mention", is_dm=False):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    agent._chat = AsyncMock(side_effect=exc)
    answer = asyncio.run(
        agent.reply(
            conversation="c", user_id=user_id, text="hey", channel_id="D1" if is_dm else "C1",
            thread_ts=None, is_dm=is_dm, trigger=trigger,
            public_veto=not is_dm, safety_review=not is_dm,
        )
    )
    return agent, answer


def test_public_errors_are_plain_and_never_leak_the_setup(tmp_path, monkeypatch):
    from bot.ai.agent import QuotaExhausted

    for exc in (
        Exception("Error code: 401 - Incorrect API key provided: sk-abc at https://internal.example"),
        QuotaExhausted("primary", kind="upstream"),
        QuotaExhausted("primary", "fallback at https://internal.example died", kind="daily"),
        RuntimeError("weird upstream thing at 10.0.0.4"),
    ):
        agent, answer = _failing_turn(tmp_path, monkeypatch, exc)
        # It used to match the public veto, ask the dead provider for a rewrite
        # and end up as "that one's about my own setup".
        assert answer != PUBLIC_VETO_REPLY
        assert agent._chat.await_count == 1
        for leak in (".env", "AI_API_KEY", "setup", "internal", "10.0.0.4", "sk-abc", "401"):
            assert leak not in answer
        assert "again" in answer or "resets" in answer


def test_errors_are_not_stored_as_things_the_bot_said(tmp_path, monkeypatch):
    agent, answer = _failing_turn(tmp_path, monkeypatch, RuntimeError("boom"))
    assert answer
    assert [row["role"] for row in agent.db.history("c", 10)] == ["user"]


def test_unprompted_turns_stay_quiet_when_they_fail(tmp_path, monkeypatch):
    for trigger in ("ambient", "thread_followup"):
        _, answer = _failing_turn(tmp_path, monkeypatch, RuntimeError("boom"), trigger=trigger)
        assert answer == ""


def test_owner_dm_keeps_the_actionable_error(tmp_path, monkeypatch):
    _, answer = _failing_turn(
        tmp_path, monkeypatch, Exception("Error code: 401 - bad key"),
        user_id="U_OWNER", trigger="dm", is_dm=True,
    )
    assert "AI_API_KEY" in answer


def test_only_a_private_owner_turn_sees_account_names(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    for key, value in {
        "imap_host": "imap.example.com", "imap_user": "private@example.com", "imap_password": "pw",
    }.items():
        agent.db.kv_set(f"config:{key}", value)
    seen = []

    async def fake_chat(messages, *args, **kwargs):
        seen.append(messages[0]["content"])
        return _response("ok"), "primary"

    agent._chat = fake_chat
    for user, is_dm in (("U1", False), ("U_OWNER", False), ("U_OWNER", True)):
        asyncio.run(
            agent.reply(
                conversation="c", user_id=user, text="hey", channel_id="C1",
                thread_ts=None, is_dm=is_dm, trigger="dm" if is_dm else "mention",
            )
        )
    guest, owner_public, owner_dm = seen
    assert "private@example.com" not in guest + owner_public
    assert "- Email: connected (owner only)" in guest
    assert "private@example.com" in owner_dm


def test_a_tool_error_does_not_switch_off_the_public_backstops(tmp_path, monkeypatch):
    """A failed tool call is not a failed turn: the answer still gets screened."""
    agent = _agent(tmp_path)
    monkeypatch.setattr(
        "bot.ai.agent.channel_info",
        AsyncMock(return_value={"is_private": False, "name": "general"}),
    )
    agent.toolbox.execute = AsyncMock(return_value='{"error": "not found"}')
    replies = [
        _response(tool_calls=[_tool_call("search_slack", '{"query": "x"}')]),
        _response("my vps keeps the token in my .env"),
        _response("my vps keeps the token in my .env"),
    ]

    async def fake_chat(messages, *args, **kwargs):
        return replies.pop(0), "primary"

    agent._chat = fake_chat
    assert _public_turn(agent) == PUBLIC_VETO_REPLY


def test_an_explanation_that_opens_with_the_silence_token_is_kept():
    from bot.ai.agent import NO_REPLY, normalize_no_reply

    kept = "`[NO_REPLY]` means i'm not going to answer."
    assert normalize_no_reply(kept) == kept
    for text in ("[NO_REPLY] (not for me)", "`[NO_REPLY]` - side chatter", "[NO_REPLY]: not mine"):
        assert normalize_no_reply(text) == NO_REPLY, text


def test_code_model_routing_stays_fast_on_long_path_like_input():
    import time

    from bot.ai.agent import STRONG_CODE_RE

    started = time.perf_counter()
    for text in ("a/" * 16000, "a." * 16000, "a-" * 16000):
        STRONG_CODE_RE.search(text)
    assert time.perf_counter() - started < 1.0
    assert STRONG_CODE_RE.search("look at routes/auth.py")
    assert STRONG_CODE_RE.search("see hackclub/site#12")
    assert not STRONG_CODE_RE.search("is node.js still cool")
