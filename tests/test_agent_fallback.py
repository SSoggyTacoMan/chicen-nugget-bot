import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.ai.agent import Agent, QuotaExhausted
from bot.ai.budget import utc_day
from bot.ai.providers import FallbackProvider
from bot.ai.quota import back_notified_key
from bot.db import Database

UPSTREAM_ERROR = (
    "Error code: 402 - {'error': {'message': 'Insufficient credits. "
    "Add more using https://openrouter.ai/settings/credits', "
    "'code': 402, 'metadata': {'limit_source': 'openrouter_credits'}}}"
)


def _settings(tmp_path):
    return SimpleNamespace(
        bot_name="nugget",
        owner_user_id="U_OWNER",
        ai_enabled=True,
        ai_api_key="primary-key",
        ai_base_url="https://ai.hackclub.com/proxy/v1",
        ai_model="primary-model",
        ai_fallback_model="primary-backup",
        ai_assistant_model="assistant-model",
        ai_assistant_fallback_model="assistant-backup",
        ai_code_model=None,
        ai_code_fallback_model=None,
        ai_embedding_model=None,
        ai_max_tokens=500,
        ai_history_limit=5,
        ai_max_context_chars=4000,
        ai_daily_budget_usd=0.0,
        ai_user_daily_budget_usd=0.5,
        ai_gate_model="gate",
        imagine_model="image-model",
        imagine_fallback_model=None,
        ai_image_cost_usd=0.04,
        tts_model="tts-model",
        tts_voice="Aiden",
        tts_language="English",
        tts_style=None,
        tts_max_chars=500,
        tts_cost_per_1k_chars=0.02,
        transcribe_model="audio-model",
        transcribe_fallback_model="audio-backup",
        ai_router_base_url="https://router.example/v1",
        ai_router_api_key="fallback-key",
        ai_router_models=("fallback-model",),
        ai_router_supports_tools=False,
        data_dir=tmp_path,
        repo_url="https://github.com/repo",
        is_admin=lambda user_id: user_id == "U_OWNER",
    )


def _response(text="fallback answer"):
    res = MagicMock()
    choice = MagicMock()
    choice.message.content = text
    choice.message.tool_calls = []
    res.choices = [choice]
    res.usage = None
    return res


def _agent(tmp_path):
    db = Database(tmp_path / "agent.db")
    db.init()
    settings = _settings(tmp_path)
    client = AsyncMock()
    agent = Agent(settings, db, client=client, user_client=None, bot_user_id="U_BOT")
    agent.llm = MagicMock()
    agent.llm.chat.completions.create = AsyncMock(side_effect=Exception(UPSTREAM_ERROR))
    fallback_client = MagicMock()
    fallback_client.chat.completions.create = AsyncMock(return_value=_response())
    provider = FallbackProvider(
        base_url="https://router.example/v1",
        api_key="fallback-key",
        models=("fallback-model",),
    )
    agent._fallback = lambda: (fallback_client, provider)
    return agent, db, fallback_client


def test_chat_switches_to_fallback_on_upstream_quota_error(tmp_path):
    agent, db, fallback_client = _agent(tmp_path)

    async def run():
        response, provider = await agent._chat(
            [{"role": "user", "content": "hello"}],
            tools=True,
            user_id="U_OWNER",
        )
        assert response.choices[0].message.content == "fallback answer"
        assert provider == "fallback"

    asyncio.run(run())

    _, kwargs = fallback_client.chat.completions.create.call_args
    assert kwargs["model"] == "fallback-model"
    assert "tools" not in kwargs
    assert "upstream credits are empty" in kwargs["messages"][-1]["content"]
    # an upstream billing error is a short cooldown, not a day-long block
    assert db.kv_get(f"quota:hcai:{utc_day()}") is None
    assert db.kv_get("quota:hcai:cooldown")
    assert db.kv_get("quota:hcai:kind") == "upstream"
    agent.client.chat_postMessage.assert_awaited_once()


def test_daily_fallback_footer_says_whose_budget_it_is(tmp_path):
    agent, _, _ = _agent(tmp_path)
    footer = agent._fallback_footer("daily")
    assert "my hack club ai daily budget" in footer
    assert "fallback ai" in footer
    assert "00:00 UTC" in footer


def test_fallback_strips_the_ops_manual(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    messages = [
        {"role": "system", "content": "core prompt\n\nops manual"},
        {"role": "user", "content": "hello"},
    ]

    async def run():
        await agent._chat(
            messages,
            tools=True,
            fallback_system="core prompt",
        )

    asyncio.run(run())
    _, kwargs = fallback_client.chat.completions.create.call_args
    assert kwargs["messages"][0]["content"] == "core prompt"
    assert "upstream credits are empty" in kwargs["messages"][-1]["content"]


def test_tool_capable_fallback_keeps_tools_and_the_full_prompt(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    provider = FallbackProvider(
        base_url="https://router.example/v1",
        api_key="fallback-key",
        models=("fallback-model",),
        supports_tools=True,
    )
    agent._fallback = lambda: (fallback_client, provider)
    messages = [
        {"role": "system", "content": "core prompt\n\nops manual"},
        {"role": "user", "content": "hello"},
    ]

    async def run():
        _, used = await agent._chat(
            messages,
            tools=True,
            fallback_system="core prompt",
        )
        assert used == "fallback"

    asyncio.run(run())
    _, kwargs = fallback_client.chat.completions.create.call_args
    assert "tools" in kwargs
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["messages"][0]["content"] == "core prompt\n\nops manual"
    assert "have no tools" not in json.dumps(kwargs["messages"])


def test_chat_switches_to_fallback_on_daily_limit(tmp_path):
    agent, db, _ = _agent(tmp_path)
    agent.llm.chat.completions.create = AsyncMock(
        side_effect=Exception("429 Daily spending limit of $3 reached")
    )

    async def run():
        _, provider = await agent._chat(
            [{"role": "user", "content": "hello"}], tools=False
        )
        assert provider == "fallback"

    asyncio.run(run())
    assert db.kv_get(f"quota:hcai:{utc_day()}") == "empty"
    assert db.kv_get("quota:hcai:cooldown") is None


def test_primary_success_after_outage_pings_owner(tmp_path):
    agent, db, _ = _agent(tmp_path)
    db.kv_set("quota:hcai:cooldown", "0")
    db.kv_set("quota:hcai:outage", "upstream")
    agent.llm.chat.completions.create = AsyncMock(return_value=_response("back"))

    async def run():
        response, provider = await agent._chat(
            [{"role": "user", "content": "hello"}], tools=False
        )
        assert response.choices[0].message.content == "back"
        assert provider == "primary"

    asyncio.run(run())
    agent.client.chat_postMessage.assert_awaited_once()
    assert db.kv_get("quota:hcai:outage") is None
    assert db.kv_get(back_notified_key()) == "1"


def test_upstream_cooldown_skips_primary_on_the_next_turn(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)

    async def run():
        await agent._chat([{"role": "user", "content": "one"}], tools=False)
        await agent._chat([{"role": "user", "content": "two"}], tools=False)

    asyncio.run(run())
    agent.llm.chat.completions.create.assert_awaited_once()
    assert fallback_client.chat.completions.create.await_count == 2


def test_chat_raises_quota_error_when_fallback_also_fails(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    fallback_client.chat.completions.create = AsyncMock(
        side_effect=Exception("fallback model unavailable")
    )

    with pytest.raises(QuotaExhausted) as exc:
        asyncio.run(
            agent._chat(
                [{"role": "user", "content": "hello"}],
                tools=False,
            )
        )
    assert "fallback model unavailable" in str(exc.value)
    assert exc.value.kind == "upstream"


def test_quota_error_without_fallback_asks_to_configure_one(tmp_path):
    agent, _, _ = _agent(tmp_path)
    agent._fallback = lambda: None

    with pytest.raises(QuotaExhausted) as exc:
        asyncio.run(
            agent._chat([{"role": "user", "content": "hello"}], tools=False)
        )
    assert exc.value.fallback is None
    message = agent._friendly_error(exc.value)
    assert "add a fallback endpoint" in message


def test_non_quota_primary_error_does_not_use_fallback(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    agent.llm.chat.completions.create = AsyncMock(
        side_effect=Exception("model not found")
    )

    with pytest.raises(Exception) as exc:
        asyncio.run(
            agent._chat(
                [{"role": "user", "content": "hello"}],
                tools=False,
            )
        )
    assert "model not found" in str(exc.value)
    fallback_client.chat.completions.create.assert_not_awaited()


def test_quota_notice_is_sent_once_per_reason_per_day(tmp_path):
    agent, db, _ = _agent(tmp_path)

    async def run():
        await agent._chat([{"role": "user", "content": "one"}], tools=False)
        await agent._chat([{"role": "user", "content": "two"}], tools=False)

    asyncio.run(run())
    agent.client.chat_postMessage.assert_awaited_once()
    assert db.kv_get(f"quota:hcai:notified:{utc_day()}:upstream") == "1"


def test_fallback_provider_prefers_db_over_env(tmp_path):
    from bot.ai.providers import fallback_provider

    db = Database(tmp_path / "router.db")
    db.init()
    settings = _settings(tmp_path)
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.api_key == "fallback-key"
    assert provider.model == "fallback-model"

    db.kv_set("config:ai_router_api_key", "db-key")
    db.kv_set("config:ai_router_models", "db-model,db-backup")
    db.kv_set("config:ai_router_base_url", "https://db.example/v1")
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.api_key == "db-key"
    assert provider.models == ("db-model", "db-backup")
    assert provider.model == "db-model"
    assert provider.base_url == "https://db.example/v1"
    assert provider.supports_tools is False


def test_fallback_provider_reads_tools_flag(tmp_path):
    from bot.ai.providers import fallback_provider

    db = Database(tmp_path / "router-tools.db")
    db.init()
    settings = _settings(tmp_path)

    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.supports_tools is False

    settings.ai_router_supports_tools = True
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.supports_tools is True

    db.kv_set("config:ai_router_supports_tools", "false")
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.supports_tools is False


def test_chat_tries_fallback_models_in_order(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    fallback_client.chat.completions.create = AsyncMock(
        side_effect=[Exception("first unavailable"), _response("second answer")]
    )
    from bot.ai.providers import FallbackProvider

    provider = FallbackProvider(
        base_url="https://router.example/v1",
        api_key="fallback-key",
        models=("first/model", "second/model"),
    )
    agent._fallback = lambda: (fallback_client, provider)

    async def run():
        response, used = await agent._chat(
            [{"role": "user", "content": "hello"}], tools=False
        )
        assert response.choices[0].message.content == "second answer"
        assert used == "fallback"

    asyncio.run(run())
    calls = fallback_client.chat.completions.create.call_args_list
    assert [call.kwargs["model"] for call in calls] == ["first/model", "second/model"]


def test_fallback_tools_are_decided_per_model(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    fallback_client.chat.completions.create = AsyncMock(
        side_effect=[Exception("first unavailable"), _response("second answer")]
    )
    provider = FallbackProvider(
        base_url="https://router.example/v1",
        api_key="fallback-key",
        models=("no-tools/model", "tools/model"),
        supports_tools=False,
        tool_policy=(("tools/model", True),),
    )
    agent._fallback = lambda: (fallback_client, provider)

    async def run():
        response, used = await agent._chat(
            [{"role": "user", "content": "hello"}], tools=True
        )
        assert response.choices[0].message.content == "second answer"
        assert used == "fallback"

    asyncio.run(run())
    first, second = [
        call.kwargs for call in fallback_client.chat.completions.create.call_args_list
    ]
    assert first["model"] == "no-tools/model"
    assert "tools" not in first
    assert "have no tools" in first["messages"][-1]["content"]
    assert second["model"] == "tools/model"
    assert second["tool_choice"] == "auto"
    assert "tools" in second
    assert "have no tools" not in json.dumps(second["messages"])


def test_tool_policy_overrides_provider_default(tmp_path):
    provider = FallbackProvider(
        base_url="https://router.example/v1",
        api_key="fallback-key",
        models=("a/x", "a/ok", "b/x"),
        supports_tools=True,
        tool_policy=(("a/*", False), ("a/ok", True)),
    )
    assert provider.supports_tools_for("a/x") is False
    assert provider.supports_tools_for("a/ok") is True
    assert provider.supports_tools_for("b/x") is True
    assert provider.supports_tools_for("") is True


def test_resolve_models_from_casual_wording():
    from bot.ai.providers import only_tools_policy, resolve_models

    models = (
        "deepseek/deepseek-v4.1-flash",
        "deepseek/deepseek-v4.1-flash:free",
        "openai/gpt-6.1-sol",
        "anthropic/claude-haiku-5.5",
    )
    assert resolve_models("deepseek 4.1 flash free", models) == (
        "deepseek/deepseek-v4.1-flash:free",
    )
    assert resolve_models(
        "turn on tools for the fallback provider 9router with oc deepseek "
        "4.1 flash free only",
        models,
    ) == ("deepseek/deepseek-v4.1-flash:free",)
    assert resolve_models("deepseek", models) == (
        "deepseek/deepseek-v4.1-flash",
        "deepseek/deepseek-v4.1-flash:free",
    )
    assert resolve_models("9router", models) == ()
    assert resolve_models("zzz nonsense", models) == ()

    policy, matched = only_tools_policy("deepseek 4.1 flash free", models)
    assert matched == ("deepseek/deepseek-v4.1-flash:free",)
    assert policy == "*=off,deepseek/deepseek-v4.1-flash:free=on"


def test_fallback_provider_parses_model_tool_policy(tmp_path):
    from bot.ai.providers import fallback_provider

    db = Database(tmp_path / "policy.db")
    db.init()
    settings = _settings(tmp_path)
    settings.ai_router_models = ("model-a", "deepseek/chat", "other")
    settings.ai_router_model_tools = "model-a=on,deepseek/*=off"

    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.supports_tools_for("model-a") is True
    assert provider.supports_tools_for("deepseek/chat") is False
    assert provider.supports_tools_for("other") is False

    db.kv_set("config:ai_router_model_tools", "other = ON")
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.supports_tools_for("other") is True


def test_redact_error_strips_key_shaped_text():
    from bot.ai.agent import redact_error

    raw = (
        "Error code: 401 - invalid key " + "sk" + "-or-v1-abcdef1234567890abcdef "
        "Authorization: Bearer hunter2secret `x`\n next line"
    )
    out = redact_error(raw)
    assert "sk-or-v1" not in out
    assert "hunter2secret" not in out
    assert "`" not in out
    assert "\n" not in out
    assert "401" in out
    assert len(redact_error("x" * 10 + " y" * 300)) <= 200


def _failing_fallback_agent(tmp_path, *, owner=True):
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
    settings.owner_user_id = "U_OWNER" if owner else "U_SOMEONE_ELSE"
    settings.repo_url = "https://github.com/repo"
    settings.thread_summary_allowed.return_value = False
    settings.is_admin.return_value = False
    settings.is_moderator.return_value = False
    db = Database(str(tmp_path / "quota.db"))
    db.init()
    agent = Agent(settings, db, client=AsyncMock(), user_client=None, bot_user_id="U_BOT")
    agent._chat = AsyncMock(
        side_effect=QuotaExhausted(
            "Spending limit reached",
            "Error code: 429 - free model rate limited, key " + "sk" + "-or-v1-abcdef1234567890abcd",
            kind="daily",
        )
    )
    return agent


def _quota_reply(agent):
    return asyncio.run(
        agent.reply(
            conversation="dm:U_OWNER",
            user_id="U_OWNER",
            text="hi",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
        )
    )


def test_owner_sees_why_the_fallback_failed(tmp_path):
    answer = _quota_reply(_failing_fallback_agent(tmp_path))
    assert "also failed" in answer
    assert "fallback said:" in answer
    assert "429" in answer
    assert "sk-or-v1" not in answer


def test_non_owner_does_not_see_fallback_details(tmp_path):
    answer = _quota_reply(_failing_fallback_agent(tmp_path, owner=False))
    assert "also failed" in answer
    assert "fallback said:" not in answer


def test_owner_in_a_channel_does_not_see_fallback_details(tmp_path):
    agent = _failing_fallback_agent(tmp_path)
    agent._location = AsyncMock(return_value="the channel #general")
    answer = asyncio.run(
        agent.reply(
            conversation="ch:C1:1.0",
            user_id="U_OWNER",
            text="hi",
            channel_id="C1",
            thread_ts="1.0",
            is_dm=False,
        )
    )
    assert "also failed" in answer
    assert "fallback said:" not in answer


def _length_cut():
    """A reasoning model that spent the whole token cap thinking."""
    res = _response("")
    res.choices[0].finish_reason = "length"
    return res


def test_chat_retries_same_model_when_tokens_run_out_before_text(tmp_path):
    agent, _, fallback_client = _agent(tmp_path)
    agent.llm.chat.completions.create = AsyncMock(
        side_effect=[_length_cut(), _response("real answer")]
    )

    async def run():
        response, provider = await agent._chat(
            [{"role": "user", "content": "hello"}],
            tools=False,
            max_tokens=150,
            user_id="U_OWNER",
        )
        assert response.choices[0].message.content == "real answer"
        assert provider == "primary"

    asyncio.run(run())

    calls = agent.llm.chat.completions.create.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["model"] == calls[1].kwargs["model"]
    assert calls[0].kwargs["max_tokens"] == 150
    assert calls[1].kwargs["max_tokens"] > 150
    fallback_client.chat.completions.create.assert_not_awaited()


def test_strict_complete_raises_instead_of_returning_an_error_sentence(tmp_path):
    agent, _, _ = _agent(tmp_path)
    agent.llm.chat.completions.create = AsyncMock(side_effect=RuntimeError("boom"))
    agent._fallback = lambda: None

    async def run():
        # the default stays friendly for text a person reads
        friendly = await agent.complete(system="s", text="t")
        assert isinstance(friendly, str) and friendly
        with pytest.raises(Exception):
            await agent.complete(system="s", text="t", strict=True)

    asyncio.run(run())
