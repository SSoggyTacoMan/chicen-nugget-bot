from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from bot.ai.agent import Agent
from bot.ai.llm import (
    AnthropicChatClient,
    anthropic_messages_url,
    detect_provider,
    from_anthropic_response,
    is_transient_error,
    make_chat_client,
    normalize_provider,
    to_anthropic_messages,
    to_anthropic_tool_choice,
    to_anthropic_tools,
)
from bot.ai.providers import fallback_provider, main_provider
from bot.db import Database


def _settings(**overrides):
    values = dict(
        bot_name="nugget",
        owner_user_id="U_OWNER",
        ai_enabled=True,
        ai_api_key="primary-key",
        ai_base_url="https://api.anthropic.com",
        ai_provider="auto",
        ai_model="claude-main",
        ai_fallback_model=None,
        ai_assistant_model="claude-main",
        ai_assistant_fallback_model=None,
        ai_assistant_fast_model=None,
        ai_assistant_fast_fallback_model=None,
        ai_code_model=None,
        ai_code_fallback_model=None,
        ai_embedding_model=None,
        ai_embedding_base_url="",
        ai_embedding_api_key=None,
        ai_max_tokens=500,
        ai_history_limit=5,
        ai_max_context_chars=4000,
        ai_daily_budget_usd=0.0,
        ai_user_daily_budget_usd=0.5,
        ai_gate_model="gate",
        imagine_model="image-model",
        imagine_fallback_model=None,
        ai_image_cost_usd=0.04,
        tts_model=None,
        tts_voice="Aiden",
        tts_language="English",
        tts_style=None,
        tts_max_chars=500,
        tts_cost_per_1k_chars=0.02,
        transcribe_model="audio-model",
        transcribe_fallback_model=None,
        ai_router_base_url="",
        ai_router_api_key=None,
        ai_router_models=(),
        ai_router_provider="auto",
        data_dir=".",
        repo_url="https://github.com/repo",
        is_admin=lambda user_id: user_id == "U_OWNER",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _response(text="fallback answer"):
    res = MagicMock()
    choice = MagicMock()
    choice.message.content = text
    choice.message.tool_calls = []
    res.choices = [choice]
    res.usage = None
    return res


# ---------------------------------------------------------------- detection


def test_normalize_and_detect_providers():
    assert normalize_provider("Anthropic-Compatible") == "anthropic"
    assert normalize_provider("claude") == "anthropic"
    assert normalize_provider("openai_compatible") == "openai"
    assert normalize_provider("wat") == "auto"
    assert normalize_provider(None) == "auto"

    assert detect_provider("auto", "https://api.anthropic.com") == "anthropic"
    assert detect_provider("auto", "https://api.z.ai/api/anthropic") == "anthropic"
    assert detect_provider("auto", "https://x.example/v1/messages") == "anthropic"
    assert detect_provider("auto", "https://openrouter.ai/api/v1") == "openai"
    # An explicit setting wins over the URL.
    assert detect_provider("openai", "https://api.anthropic.com") == "openai"
    assert detect_provider("anthropic", "https://ai.hackclub.com/proxy/v1") == "anthropic"


def test_anthropic_messages_url_accepts_all_base_styles():
    assert anthropic_messages_url("https://api.anthropic.com") == (
        "https://api.anthropic.com/v1/messages"
    )
    assert anthropic_messages_url("https://api.anthropic.com/v1") == (
        "https://api.anthropic.com/v1/messages"
    )
    assert anthropic_messages_url("https://api.anthropic.com/v1/") == (
        "https://api.anthropic.com/v1/messages"
    )
    assert anthropic_messages_url("https://api.anthropic.com/v1/messages") == (
        "https://api.anthropic.com/v1/messages"
    )
    assert anthropic_messages_url("https://api.z.ai/api/anthropic") == (
        "https://api.z.ai/api/anthropic/v1/messages"
    )


def test_make_chat_client_picks_the_right_protocol():
    openai = make_chat_client(
        provider="auto",
        base_url="https://openrouter.ai/api/v1",
        api_key="k",
    )
    anthropic = make_chat_client(
        provider="auto",
        base_url="https://api.anthropic.com",
        api_key="k",
    )
    try:
        assert openai.provider == "openai"
        assert anthropic.provider == "anthropic"
        assert hasattr(openai, "embeddings")
        assert not hasattr(anthropic, "embeddings")
    finally:
        asyncio.run(openai.close())
        asyncio.run(anthropic.close())


def test_is_transient_error():
    assert is_transient_error("Error code: 503 - overloaded")
    assert is_transient_error("Error code: 429 - slow down")
    assert is_transient_error("Connection error.")
    assert is_transient_error("Error code: 402 - payment required")
    assert not is_transient_error("model not found")


# ---------------------------------------------------------------- conversion


def test_to_anthropic_messages_converts_tools_and_merges_roles():
    messages = [
        {"role": "system", "content": "core prompt"},
        {"role": "system", "content": "ops manual"},
        {"role": "user", "content": "weather?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"location": "SF"}',
                    },
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "get_time", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        {"role": "tool", "tool_call_id": "call_2", "content": "noon"},
    ]

    system, converted = to_anthropic_messages(messages, tools=True)

    assert system == "core prompt\n\nops manual"
    assert [message["role"] for message in converted] == [
        "user",
        "assistant",
        "user",
    ]
    assert converted[0]["content"][0] == {"type": "text", "text": "weather?"}
    assert converted[1]["content"][0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "get_weather",
        "input": {"location": "SF"},
    }
    assert converted[1]["content"][1]["name"] == "get_time"
    assert converted[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "call_1", "content": "sunny"},
        {"type": "tool_result", "tool_use_id": "call_2", "content": "noon"},
    ]


def test_to_anthropic_messages_text_only_fallback_has_no_tool_blocks():
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
    ]

    _, converted = to_anthropic_messages(messages, tools=False)

    serialized = json.dumps(converted)
    assert "tool_use" not in serialized
    assert "tool_result" not in serialized
    assert "[called get_weather]" in serialized
    assert "[tool result] sunny" in serialized


def test_to_anthropic_messages_converts_images():
    _, converted = to_anthropic_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,aGVsbG8="
                        },
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://files.example/cat.png"},
                    },
                ],
            }
        ]
    )

    blocks = converted[0]["content"]
    assert blocks[0] == {"type": "text", "text": "what is this?"}
    assert blocks[1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": "aGVsbG8=",
        },
    }
    assert blocks[2] == {
        "type": "image",
        "source": {"type": "url", "url": "https://files.example/cat.png"},
    }


def test_to_anthropic_tools_and_choice():
    definitions = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "current weather",
                "parameters": {
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                    "required": ["location"],
                },
            },
        }
    ]

    assert to_anthropic_tools(definitions) == [
        {
            "name": "get_weather",
            "description": "current weather",
            "input_schema": {
                "type": "object",
                "properties": {"location": {"type": "string"}},
                "required": ["location"],
            },
        }
    ]
    assert to_anthropic_tool_choice("auto", has_tools=True) == {"type": "auto"}
    assert to_anthropic_tool_choice("required", has_tools=True) == {"type": "any"}
    assert to_anthropic_tool_choice(
        {"type": "function", "function": {"name": "get_weather"}}, has_tools=True
    ) == {"type": "tool", "name": "get_weather"}
    assert to_anthropic_tool_choice("auto", has_tools=False) is None


def test_from_anthropic_response_maps_text_tools_and_usage():
    response = {
        "id": "msg_1",
        "model": "claude-x",
        "content": [
            {"type": "text", "text": "checking"},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "get_weather",
                "input": {"location": "SF"},
            },
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 12, "output_tokens": 7},
    }

    converted = from_anthropic_response(response)

    assert converted.choices[0].message.content == "checking"
    assert converted.choices[0].finish_reason == "tool_calls"
    call = converted.choices[0].message.tool_calls[0]
    assert call.id == "toolu_1"
    assert call.function.name == "get_weather"
    assert json.loads(call.function.arguments) == {"location": "SF"}
    assert converted.usage.prompt_tokens == 12
    assert converted.usage.completion_tokens == 7


# ------------------------------------------------------------ http client


def test_anthropic_client_sends_messages_tools_and_both_auth_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "model": "claude-x",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        )

    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = AnthropicChatClient(
            api_key="secret",
            base_url="https://api.anthropic.com/v1",
            http_client=http,
        )
        response = await client.chat.completions.create(
            model="claude-x",
            max_tokens=100,
            temperature=0.4,
            messages=[
                {"role": "system", "content": "be nice"},
                {"role": "user", "content": "hi"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "description": "ping",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            tool_choice="auto",
        )
        await client.close()
        return response

    response = asyncio.run(run())

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["headers"]["x-api-key"] == "secret"
    assert captured["headers"]["authorization"] == "Bearer secret"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["body"]["system"] == "be nice"
    assert captured["body"]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    ]
    assert captured["body"]["tools"][0]["name"] == "ping"
    assert captured["body"]["tool_choice"] == {"type": "auto"}
    assert response.choices[0].message.content == "ok"


def test_anthropic_client_retries_a_529_then_errors():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(529, json={"error": {"message": "overloaded"}})

    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = AnthropicChatClient(
            api_key="secret",
            base_url="https://api.anthropic.com",
            max_retries=1,
            http_client=http,
        )
        with pytest.raises(RuntimeError) as exc:
            await client.chat.completions.create(
                model="claude-x",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=10,
            )
        await client.close()
        return exc.value

    error = asyncio.run(run())
    assert len(calls) == 2
    assert "529" in str(error)


# ----------------------------------------------------------- provider wiring


def test_main_and_fallback_provider_settings(tmp_path):
    db = Database(tmp_path / "providers.db")
    db.init()
    settings = _settings(
        ai_router_base_url="https://router.example/v1",
        ai_router_api_key="fallback-key",
        ai_router_models=("model-a",),
        ai_router_provider="anthropic",
    )

    assert main_provider(settings, db) == "anthropic"
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.provider == "anthropic"
    assert provider.base_url == "https://router.example/v1"

    db.kv_set("config:ai_provider", "openai")
    db.kv_set("config:ai_router_provider", "anthropic")
    db.kv_set("config:ai_router_base_url", "https://api.z.ai/api/anthropic")
    db.kv_set("config:ai_router_models", "glm-5")

    assert main_provider(settings, db) == "openai"
    provider = fallback_provider(settings, db)
    assert provider is not None
    assert provider.provider == "anthropic"
    assert provider.models == ("glm-5",)


def test_parse_models_dedupes_and_caps_the_list():
    from bot.ai.providers import MAX_MODELS, parse_models

    assert parse_models("a, b\na, c") == ("a", "b", "c")
    assert parse_models("") == ()
    assert parse_models(None) == ()
    many = ",".join(f"model-{i}" for i in range(100))
    parsed = parse_models(many)
    assert len(parsed) == MAX_MODELS
    assert parsed[0] == "model-0"
    # a single model name is also length-capped
    assert parse_models("x" * 5000) == ("x" * 200,)


def test_agent_uses_anthropic_primary_and_falls_back_on_transient_errors(tmp_path):
    db = Database(tmp_path / "anthropic-agent.db")
    db.init()
    settings = _settings(
        ai_router_base_url="https://router.example/v1",
        ai_router_api_key="fallback-key",
        ai_router_models=("fallback-model",),
    )
    agent = Agent(settings, db, client=AsyncMock(), bot_user_id="U_BOT")

    assert agent.llm.provider == "anthropic"
    assert agent._primary_kind() == "anthropic"
    asyncio.run(agent.llm.close())

    primary = MagicMock()
    primary.chat.completions.create = AsyncMock(
        side_effect=RuntimeError("Error code: 529 - overloaded")
    )
    fallback_client = MagicMock()
    fallback_client.chat.completions.create = AsyncMock(return_value=_response())
    agent.llm = primary
    agent._primary_sig = ("anthropic", settings.ai_base_url, settings.ai_api_key)
    agent._fallback = lambda: (
        fallback_client,
        fallback_provider(settings, db),
    )

    async def run():
        response, used = await agent._chat(
            [{"role": "user", "content": "hello"}], tools=False
        )
        assert used == "fallback"
        assert response.choices[0].message.content == "fallback answer"

    asyncio.run(run())

    # No Hack Club-specific quota state should be written for another provider.
    assert db.kv_get("quota:hcai:cooldown") is None
    footer = agent._fallback_footer(agent._current_fallback_kind())
    assert "hack club" not in footer.lower()


def test_prompt_cache_only_marks_claude_models():
    from bot.ai.llm import with_prompt_cache

    messages = [
        {"role": "system", "content": "big stable prompt"},
        {"role": "system", "content": "turn note"},
        {"role": "assistant", "content": "earlier"},
        {"role": "user", "content": "hi"},
    ]
    assert with_prompt_cache(messages, "deepseek/deepseek-v4.1-flash") is messages
    marked = with_prompt_cache(messages, "anthropic/claude-sonnet-5.5")
    assert marked[0]["content"] == [
        {"type": "text", "text": "big stable prompt", "cache_control": {"type": "ephemeral"}}
    ]
    # The volatile turn note and older turns stay unmarked.
    assert marked[1]["content"] == "turn note"
    assert marked[2]["content"] == "earlier"
    assert marked[3]["content"][0]["cache_control"] == {"type": "ephemeral"}
    # The caller's list is never mutated.
    assert messages[0]["content"] == "big stable prompt"


def test_prompt_cache_marks_text_part_of_image_message():
    from bot.ai.llm import with_prompt_cache

    content = [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
    ]
    marked = with_prompt_cache(
        [{"role": "system", "content": "p"}, {"role": "user", "content": content}],
        "claude-sonnet-5-5",
    )
    assert marked[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in marked[1]["content"][1]
    assert "cache_control" not in content[0]


def test_anthropic_client_keeps_system_cache_breakpoint():
    from bot.ai.llm import AnthropicChatClient, with_prompt_cache

    captured = {}

    class Client(AnthropicChatClient):
        async def _post(self, payload):
            captured.update(payload)
            return {"content": [{"type": "text", "text": "ok"}], "usage": {}}

    client = Client(api_key="test", base_url="https://api.anthropic.com")
    messages = with_prompt_cache(
        [
            {"role": "system", "content": "stable"},
            {"role": "system", "content": "turn note"},
            {"role": "user", "content": "hi"},
        ],
        "claude-sonnet-5-5",
    )
    asyncio.run(client.create(model="claude-sonnet-5-5", messages=messages))
    assert captured["system"] == [
        {"type": "text", "text": "stable", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "turn note"},
    ]
