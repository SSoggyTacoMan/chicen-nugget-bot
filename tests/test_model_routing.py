from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from bot.ai.agent import Agent


def test_code_model_routing_uses_code_model_after_code_tools():
    settings = MagicMock()
    settings.ai_api_key = "key"
    settings.ai_base_url = "https://ai.example.com/v1"
    settings.ai_model = "bot-chat"
    settings.ai_fallback_model = None
    settings.ai_assistant_model = "boi-chat"
    settings.ai_assistant_fast_model = "boi-fast"
    settings.ai_assistant_fast_fallback_model = "boi-fast-fallback"
    settings.ai_assistant_fallback_model = None
    settings.ai_code_model = "code-model"
    settings.ai_code_fallback_model = "code-fallback"
    settings.ai_daily_budget_usd = 0
    settings.ai_user_daily_budget_usd = 0
    settings.ai_enabled = True
    db = MagicMock()
    db.kv_get.return_value = None

    agent = Agent(
        settings,
        db,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
    )

    assert agent._models_for(False) == ["bot-chat"]
    assert agent._models_for(False, code=True) == [
        "code-model",
        "code-fallback",
        "bot-chat",
    ]
    assert agent._models_for(True) == ["boi-chat", "bot-chat"]
    assert agent._models_for(True, fast=True) == [
        "boi-fast",
        "boi-fast-fallback",
        "boi-chat",
        "bot-chat",
    ]
    assert agent._models_for(False, fast=True) == ["bot-chat"]
    assert agent._models_for(True, code=True) == [
        "code-model",
        "code-fallback",
        "boi-chat",
        "bot-chat",
    ]
    assert agent._models_for(True, code=True, fast=True) == [
        "code-model",
        "code-fallback",
        "boi-chat",
        "bot-chat",
    ]


def test_simple_chat_detection(tmp_path):
    settings = MagicMock()
    settings.ai_api_key = "key"
    settings.ai_base_url = "https://ai.example.com/v1"
    settings.ai_model = "bot-chat"
    settings.ai_fallback_model = None
    settings.ai_assistant_model = "boi-chat"
    settings.ai_assistant_fast_model = "boi-fast"
    settings.ai_assistant_fast_fallback_model = "boi-fast-fallback"
    settings.ai_assistant_fallback_model = None
    settings.ai_code_model = None
    settings.ai_code_fallback_model = None
    settings.ai_daily_budget_usd = 0
    settings.ai_user_daily_budget_usd = 0
    settings.ai_enabled = True
    db = MagicMock()
    db.kv_get.return_value = None
    agent = Agent(settings, db, client=AsyncMock(), user_client=None, bot_user_id="U_BOT")

    assert agent._simple_chat("hey, what's up?")
    assert agent._simple_chat("who built you?")
    assert not agent._simple_chat("can you check my calendar?")
    assert not agent._simple_chat("debug this traceback")
    assert not agent._simple_chat("look at https://example.com")
    assert not agent._simple_chat("what's up?", images=["data:image/png;base64,abc"])


def test_everyday_words_do_not_pick_the_code_model():
    from bot.ai.agent import wants_code_model

    for text in (
        "i failed the test",
        "can you review this movie",
        "we should build a treehouse",
        "how do i fix my sleep schedule",
        "is node.js still cool",
        "",
    ):
        assert not wants_code_model(text), text
    for text in (
        "debug this traceback",
        "open a pr for that",
        "look at acme/widget#42",
        "why does routes/auth.py redirect twice",
        "the build and the tests are both red",
        "fix this function",
    ):
        assert wants_code_model(text), text


def test_someone_elses_context_does_not_pick_the_code_model(tmp_path):
    import asyncio

    from test_agent_loop import _agent, _response

    agent = _agent(tmp_path)
    seen = []

    async def fake_chat(messages, **kwargs):
        seen.append(kwargs["code"])
        return _response("ok"), "primary"

    agent._chat = fake_chat
    asyncio.run(
        agent.reply(
            conversation="c", user_id="U1", text="lol true", channel_id="D1", thread_ts=None,
            is_dm=True, context="sam: my github repo needs a refactor",
        )
    )
    assert seen == [False]
