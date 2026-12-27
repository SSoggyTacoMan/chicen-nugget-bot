import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.features import ai_commands
from bot.runtime import runtime


def _settings(**overrides):
    values = {
        "ai_enabled": True,
        "ai_max_tokens": 900,
        "bot_name": "nugget",
        "ai_allowed": lambda channel: channel == "C1",
        "chat_chunk_max": 2,
        "chat_chunk_delay": 0,
        "owner_user_id": "U_OWNER",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _command(text="", channel="C1", user="U1"):
    return {"text": text, "channel_id": channel, "user_id": user}


def test_ask_reports_disabled_ai_and_channel_permission(monkeypatch):
    old = (runtime.settings, runtime.agent, runtime.budget)
    runtime.settings = _settings(ai_enabled=False)
    runtime.agent = None
    runtime.budget = None
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)
        asyncio.run(ai_commands.cmd_ask(AsyncMock(), _command("hello"), SimpleNamespace()))
        assert "ai brain isn't configured" in ephemeral.await_args.args[3]

        runtime.settings = _settings()
        runtime.agent = SimpleNamespace(complete=AsyncMock())
        asyncio.run(
            ai_commands.cmd_ask(
                AsyncMock(), _command("hello", channel="C2"), SimpleNamespace()
            )
        )
        assert "not allowed" in ephemeral.await_args.args[3]
    finally:
        runtime.settings, runtime.agent, runtime.budget = old


def test_ask_validates_empty_question_and_rate_limit(monkeypatch):
    old = (runtime.settings, runtime.agent, runtime.budget)
    runtime.settings = _settings()
    runtime.agent = SimpleNamespace(complete=AsyncMock())
    runtime.budget = None
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(ai_commands, "user_retry_after", lambda _user: 0)
        asyncio.run(ai_commands.cmd_ask(AsyncMock(), _command(" "), SimpleNamespace()))
        assert "usage: `/nugget ask" in ephemeral.await_args.args[3]

        monkeypatch.setattr(ai_commands, "user_retry_after", lambda _user: 7)
        asyncio.run(ai_commands.cmd_ask(AsyncMock(), _command("hello"), SimpleNamespace()))
        assert "try again in 7s" in ephemeral.await_args.args[3]
    finally:
        runtime.settings, runtime.agent, runtime.budget = old


def test_ask_answers_and_posts_the_result(monkeypatch):
    old = (runtime.settings, runtime.agent, runtime.budget)
    runtime.settings = _settings()
    complete = AsyncMock(return_value="the answer")
    runtime.agent = SimpleNamespace(complete=complete)
    runtime.budget = None
    try:
        ephemeral = AsyncMock()
        answer = AsyncMock()
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(ai_commands, "_post_answer", answer)
        monkeypatch.setattr(ai_commands, "user_retry_after", lambda _user: 0)
        asyncio.run(
            ai_commands.cmd_ask(AsyncMock(), _command("what is up?"), SimpleNamespace())
        )
        assert "thinking" in ephemeral.await_args.args[3]
        complete.assert_awaited_once()
        answer.assert_awaited_once()
        assert answer.await_args.args[3] == "what is up?"
        assert answer.await_args.args[4] == "the answer"
    finally:
        runtime.settings, runtime.agent, runtime.budget = old


def test_post_answer_skips_the_gate_in_dms(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings()
    try:
        post = AsyncMock()
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_commands, "post", post)
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)

        asyncio.run(
            ai_commands._post_answer(
                SimpleNamespace(), "D1", "U1", "question", "**answer**"
            )
        )
        assert post.await_count == 1
        assert "*answer*" in post.await_args.args[2]
        assert ephemeral.await_count == 0
    finally:
        runtime.settings = old


def test_post_answer_handles_safety_verdicts(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings()
    try:
        post = AsyncMock()
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_commands, "post", post)
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)

        monkeypatch.setattr(
            ai_commands,
            "_public_verdict",
            AsyncMock(
                return_value=SimpleNamespace(allowed=False, unavailable=False)
            ),
        )
        asyncio.run(
            ai_commands._post_answer(SimpleNamespace(), "C1", "U1", "q", "answer")
        )
        assert "can't post that answer" in ephemeral.await_args.args[3]
        assert post.await_count == 0

        monkeypatch.setattr(
            ai_commands,
            "_public_verdict",
            AsyncMock(
                return_value=SimpleNamespace(allowed=False, unavailable=True)
            ),
        )
        asyncio.run(
            ai_commands._post_answer(SimpleNamespace(), "C1", "U1", "q", "answer")
        )
        assert ai_commands.SAFETY_CHECK_DOWN in ephemeral.await_args.args[3]
    finally:
        runtime.settings = old


def test_post_answer_splits_long_replies(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings(chat_chunk_max=4, chat_chunk_delay=0)
    try:
        post = AsyncMock()
        monkeypatch.setattr(ai_commands, "post", post)
        monkeypatch.setattr(
            ai_commands,
            "_public_verdict",
            AsyncMock(return_value=SimpleNamespace(allowed=True, unavailable=False)),
        )
        monkeypatch.setattr(
            ai_commands, "chat_chunks", lambda *_args, **_kwargs: ["first", "second"]
        )
        asyncio.run(
            ai_commands._post_answer(SimpleNamespace(), "C1", "U1", "q", "answer")
        )
        assert post.await_count == 2
        assert "asked:" in post.await_args_list[0].args[2]
        assert post.await_args_list[1].args[2] == "second"
    finally:
        runtime.settings = old


def test_summarize_rejects_dms_and_short_histories(monkeypatch):
    old = (runtime.settings, runtime.agent, runtime.budget)
    runtime.settings = _settings()
    runtime.agent = SimpleNamespace(complete=AsyncMock())
    runtime.budget = None
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(ai_commands, "user_retry_after", lambda _user: 0)
        asyncio.run(
            ai_commands.cmd_summarize(AsyncMock(), _command("", "D1"), SimpleNamespace())
        )
        assert "not in DMs" in ephemeral.await_args.args[3]

        monkeypatch.setattr(ai_commands, "_fetch_transcript", AsyncMock(return_value=[]))
        asyncio.run(
            ai_commands.cmd_summarize(AsyncMock(), _command("10"), SimpleNamespace())
        )
        assert "not enough recent messages" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            ai_commands,
            "_fetch_transcript",
            AsyncMock(side_effect=RuntimeError("missing_scope")),
        )
        asyncio.run(
            ai_commands.cmd_summarize(AsyncMock(), _command("10"), SimpleNamespace())
        )
        assert "couldn't read this channel" in ephemeral.await_args.args[3]
    finally:
        runtime.settings, runtime.agent, runtime.budget = old


def test_summarize_posts_a_gated_catchup(monkeypatch):
    old = (runtime.settings, runtime.agent, runtime.budget)
    complete = AsyncMock(return_value="• shipped a thing")
    runtime.settings = _settings()
    runtime.agent = SimpleNamespace(complete=complete)
    runtime.budget = None
    try:
        ephemeral = AsyncMock()
        post = AsyncMock()
        monkeypatch.setattr(ai_commands, "post_ephemeral", ephemeral)
        monkeypatch.setattr(ai_commands, "post", post)
        monkeypatch.setattr(ai_commands, "user_retry_after", lambda _user: 0)
        monkeypatch.setattr(
            ai_commands,
            "_fetch_transcript",
            AsyncMock(return_value=["[mon] <@U1>: one", "<@U2>: two", "<@U3>: three"]),
        )
        monkeypatch.setattr(
            ai_commands,
            "_public_verdict",
            AsyncMock(return_value=SimpleNamespace(allowed=True, unavailable=False)),
        )
        asyncio.run(
            ai_commands.cmd_summarize(AsyncMock(), _command("10"), SimpleNamespace())
        )
        complete.assert_awaited_once()
        assert "catch-up for <#C1>" in post.await_args.args[2]
        assert "shipped a thing" in post.await_args.args[2]

        monkeypatch.setattr(
            ai_commands,
            "_public_verdict",
            AsyncMock(return_value=SimpleNamespace(allowed=False, unavailable=False)),
        )
        post.reset_mock()
        asyncio.run(
            ai_commands.cmd_summarize(AsyncMock(), _command("10"), SimpleNamespace())
        )
        assert post.await_count == 0
        assert "isn't something i should post" in ephemeral.await_args.args[3]
    finally:
        runtime.settings, runtime.agent, runtime.budget = old


def test_fetch_transcript_formats_and_skips_noise():
    class Client:
        async def conversations_history(self, **kwargs):
            return {
                "messages": [
                    {"subtype": "channel_join", "text": "joined"},
                    {"user": "U1", "text": "hello", "ts": "1.1"},
                    {"bot_id": "B1", "text": "bot says", "ts": "bad"},
                    {"user": "U2", "text": "", "ts": "2.2"},
                ]
            }

    lines = asyncio.run(ai_commands._fetch_transcript(Client(), "C1", 10))
    assert len(lines) == 2
    assert "bot says" in lines[0]
    assert "??:??" in lines[0]
    assert "hello" in lines[1]


def test_parse_imagine_rejects_unknown_ratio_and_caps_prompt():
    from bot.features.ai_commands import _parse_imagine

    prompt, ratio = _parse_imagine("cat --ratio 99:99")
    assert ratio == "1:1"  # unknown ratio falls back to the default
    assert prompt == "cat"
    prompt, ratio = _parse_imagine("cat --ratio 16:9")
    assert ratio == "16:9"
    long_prompt, _ = _parse_imagine("x" * 9000)
    assert len(long_prompt) == 4000
