"""Chat clients for OpenAI- and Anthropic-compatible endpoints.

The rest of the bot speaks one shape: OpenAI chat completions. Messages have
``role``/``content``, assistant turns may carry ``tool_calls``, and a response
has ``choices[0].message.content`` plus ``tool_calls``. This module wraps either
protocol behind that shape so the agent loop, budget tracker and quota watcher
do not care which API answered.

Set ``AI_PROVIDER`` (or the fallback's ``AI_ROUTER_PROVIDER``) to ``openai``,
``anthropic`` or ``auto``. ``auto`` looks at the base URL: anything containing
``anthropic`` or ending in ``/messages`` is treated as Anthropic-compatible.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
from openai import AsyncOpenAI

from bot.utils.text import redact_error

logger = logging.getLogger(__name__)

PROVIDER_AUTO = "auto"
PROVIDER_OPENAI = "openai"
PROVIDER_ANTHROPIC = "anthropic"
PROVIDERS = (PROVIDER_AUTO, PROVIDER_OPENAI, PROVIDER_ANTHROPIC)

PROVIDER_OPTIONS: tuple[tuple[str, str], ...] = (
    (PROVIDER_AUTO, "Auto-detect from URL"),
    (PROVIDER_OPENAI, "OpenAI-compatible (/chat/completions)"),
    (PROVIDER_ANTHROPIC, "Anthropic-compatible (/v1/messages)"),
)

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_RETRY_STATUSES = {429, 500, 502, 503, 504, 529}

_ALIASES = {
    "": PROVIDER_AUTO,
    "auto": PROVIDER_AUTO,
    "detect": PROVIDER_AUTO,
    "openai": PROVIDER_OPENAI,
    "openai-compatible": PROVIDER_OPENAI,
    "openai compatible": PROVIDER_OPENAI,
    "compatible": PROVIDER_OPENAI,
    "chat": PROVIDER_OPENAI,
    "chat-completions": PROVIDER_OPENAI,
    "anthropic": PROVIDER_ANTHROPIC,
    "anthropic-compatible": PROVIDER_ANTHROPIC,
    "anthropic compatible": PROVIDER_ANTHROPIC,
    "claude": PROVIDER_ANTHROPIC,
    "messages": PROVIDER_ANTHROPIC,
    "v1/messages": PROVIDER_ANTHROPIC,
}


class ChatClient:
    """Common surface: ``client.chat.completions.create(**kwargs)``."""

    provider = PROVIDER_OPENAI
    base_url = ""

    def __init__(self) -> None:
        self.chat = _ChatNamespace(self)

    async def create(self, **kwargs: Any) -> Any:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self) -> None:
        return None


class _ChatNamespace:
    def __init__(self, client: ChatClient) -> None:
        self.completions = _CompletionsNamespace(client)


class _CompletionsNamespace:
    def __init__(self, client: ChatClient) -> None:
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        return await self._client.create(**kwargs)


class OpenAIChatClient(ChatClient):
    provider = PROVIDER_OPENAI

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str,
        timeout: float = 60.0,
        max_retries: int = 1,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=self.base_url,
            timeout=timeout,
            max_retries=max_retries,
        )
        super().__init__()

    @property
    def embeddings(self) -> Any:
        """OpenAI-compatible embedding endpoint, used by semantic memory."""
        return self._client.embeddings

    async def create(self, **kwargs: Any) -> Any:
        return await self._client.chat.completions.create(**kwargs)

    async def close(self) -> None:
        await self._client.close()


class AnthropicChatClient(ChatClient):
    """Anthropic Messages API over httpx.

    Sending both ``x-api-key`` and ``Authorization: Bearer`` covers the Claude
    API and gateways (DeepSeek, z.ai, ...) that pick one or the other. No
    Anthropic SDK is needed, which keeps the bot's dependency footprint small.
    """

    provider = PROVIDER_ANTHROPIC

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str,
        timeout: float = 60.0,
        max_retries: int = 1,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        self._url = anthropic_messages_url(self.base_url)
        self._api_key = api_key or ""
        self._max_retries = max(0, int(max_retries))
        self._http = http_client or httpx.AsyncClient(timeout=timeout)
        super().__init__()

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "authorization": f"Bearer {self._api_key}",
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    async def create(self, **kwargs: Any) -> Any:
        messages = kwargs.get("messages") or []
        tools = kwargs.get("tools") or []
        system, converted = to_anthropic_messages(messages, tools=bool(tools))
        payload: dict[str, Any] = {
            "model": kwargs.get("model"),
            "max_tokens": int(kwargs.get("max_tokens") or 1200),
            "messages": converted,
        }
        if system:
            payload["system"] = _anthropic_system_blocks(messages) or system
        if kwargs.get("temperature") is not None:
            payload["temperature"] = max(
                0.0, min(1.0, float(kwargs["temperature"]))
            )
        if kwargs.get("stop") is not None:
            stop = kwargs["stop"]
            payload["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
        if tools:
            payload["tools"] = to_anthropic_tools(tools)
        choice = to_anthropic_tool_choice(
            kwargs.get("tool_choice"), has_tools=bool(tools)
        )
        if choice is not None:
            payload["tool_choice"] = choice

        data = await self._post(payload)
        return from_anthropic_response(data)

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._http.post(
                    self._url, headers=self._headers, json=payload
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(0.25 * (attempt + 1))
                    continue
                raise
            if (
                response.status_code in ANTHROPIC_RETRY_STATUSES
                and attempt < self._max_retries
            ):
                await asyncio.sleep(_retry_delay(response, attempt))
                continue
            if response.status_code >= 400:
                raise RuntimeError(
                    f"Error code: {response.status_code} - {redact_error(response.text, 600)}"
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    "invalid response from the anthropic endpoint: "
                    f"{redact_error(str(exc), 160)}"
                ) from exc
            if not isinstance(data, dict):
                raise TypeError("invalid response from the anthropic endpoint")
            return data
        raise last_error or RuntimeError("anthropic request failed")

    async def close(self) -> None:
        await self._http.aclose()


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("retry-after", "")
    try:
        return max(0.0, min(2.0, float(raw)))
    except (TypeError, ValueError):
        return 0.25 * (attempt + 1)


def normalize_provider(value: Any) -> str:
    """Map user input onto ``auto``, ``openai`` or ``anthropic``."""
    if not isinstance(value, str):
        return PROVIDER_AUTO
    key = " ".join(value.strip().lower().replace("_", "-").split())
    return _ALIASES.get(key, PROVIDER_AUTO)


def detect_provider(configured: Any, base_url: str | None) -> str:
    """Pick a protocol from an explicit setting, then fall back to the URL."""
    kind = normalize_provider(configured)
    if kind != PROVIDER_AUTO:
        return kind
    url = (base_url or "").strip().lower().rstrip("/")
    if "anthropic" in url or url.endswith("/messages"):
        return PROVIDER_ANTHROPIC
    return PROVIDER_OPENAI


def anthropic_base_url(base_url: str | None) -> str:
    """Strip a trailing ``/v1`` or ``/messages`` so the SDK-style base is clean."""
    base = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    for suffix in ("/v1/messages", "/messages", "/v1"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base or "https://api.anthropic.com"


def anthropic_messages_url(base_url: str | None) -> str:
    """Build the Messages endpoint from whatever base URL was pasted."""
    base = (base_url or "").strip().rstrip("/")
    lowered = base.lower()
    if not base:
        return "https://api.anthropic.com/v1/messages"
    if lowered.endswith("/messages"):
        return base
    if lowered.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def make_chat_client(
    *,
    provider: Any,
    base_url: str,
    api_key: str | None,
    timeout: float = 60.0,
    max_retries: int = 1,
) -> ChatClient:
    kind = detect_provider(provider, base_url)
    if kind == PROVIDER_ANTHROPIC:
        return AnthropicChatClient(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
        )
    return OpenAIChatClient(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=max_retries,
    )


def is_hackclub_ai(base_url: str | None) -> bool:
    """Whether this endpoint is Hack Club AI (which has bespoke quota state)."""
    return "hackclub" in (base_url or "").lower()


def is_transient_error(exc: Exception | str) -> bool:
    """True for provider hiccups where trying a fallback makes sense."""
    text = str(exc).lower()
    markers = (
        "429",
        "402",
        "payment required",
        "rate limit",
        "overloaded",
        "temporarily unavailable",
        "timeout",
        "timed out",
        "connection",
        "502",
        "503",
        "504",
        "500",
        "529",
        "server error",
        "bad gateway",
        "service unavailable",
    )
    return any(marker in text for marker in markers)


# --------------------------------------------------------------------------
# OpenAI -> Anthropic conversion


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") in {"text", "input_text"}:
            parts.append(str(part.get("text") or ""))
    return "\n".join(parts)


def _image_block(url: str) -> dict[str, Any] | None:
    url = (url or "").strip()
    if not url:
        return None
    if url.startswith("data:"):
        try:
            header, data = url.split(",", 1)
            media_type = header[5:].split(";", 1)[0] or "image/png"
        except ValueError:
            return None
        if not data:
            return None
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": data,
            },
        }
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in {"text", "input_text"}:
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind in {"image_url", "input_image"}:
            image = part.get("image_url") or part.get("image") or {}
            url = image.get("url") if isinstance(image, dict) else image
            block = _image_block(str(url or ""))
            if block:
                blocks.append(block)
    return blocks


def _append_message(
    messages: list[dict[str, Any]],
    role: str,
    blocks: list[dict[str, Any]],
) -> None:
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        previous = messages[-1]["content"]
        if isinstance(previous, str):
            previous = [{"type": "text", "text": previous}]
        previous.extend(blocks)
        messages[-1]["content"] = previous
    else:
        messages.append({"role": role, "content": blocks})


def _tool_use_block(call: dict[str, Any]) -> dict[str, Any] | None:
    function = call.get("function") or {}
    name = str(function.get("name") or "")
    if not name:
        return None
    raw_arguments = function.get("arguments") or "{}"
    try:
        parsed = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
    except (TypeError, ValueError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {"value": parsed}
    return {
        "type": "tool_use",
        "id": str(call.get("id") or f"toolu_{name}"),
        "name": name,
        "input": parsed,
    }


def to_anthropic_messages(
    messages: list[dict[str, Any]],
    *,
    tools: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Convert OpenAI chat messages into ``(system, anthropic_messages)``.

    Consecutive same-role turns are merged, which also turns a run of tool
    results into the single user message Anthropic expects. When ``tools`` is
    false (the text-only fallback path), tool calls and results become plain
    text so a provider that rejects orphaned tool blocks still gets context.
    """
    systems: list[str] = []
    converted: list[dict[str, Any]] = []

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")

        if role == "system":
            text = _text_from_content(content)
            if text:
                systems.append(text)
            continue

        if role == "tool":
            result = _text_from_content(content)
            if not result:
                continue
            if tools:
                _append_message(
                    converted,
                    "user",
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(message.get("tool_call_id") or ""),
                            "content": result,
                        }
                    ],
                )
            else:
                _append_message(
                    converted,
                    "user",
                    [{"type": "text", "text": f"[tool result] {result}"}],
                )
            continue

        if role == "assistant":
            blocks = _content_blocks(content)
            tool_calls = message.get("tool_calls") or []
            if tools:
                for call in tool_calls:
                    if isinstance(call, dict):
                        block = _tool_use_block(call)
                        if block:
                            blocks.append(block)
            elif tool_calls:
                names = ", ".join(
                    str((call.get("function") or {}).get("name") or "tool")
                    for call in tool_calls
                    if isinstance(call, dict)
                )
                if names:
                    blocks.append({"type": "text", "text": f"[called {names}]"})
            _append_message(converted, "assistant", blocks)
            continue

        # user (and anything unknown but conversational)
        _append_message(converted, "user", _content_blocks(content))

    return "\n\n".join(systems), converted


def to_anthropic_tools(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for item in definitions:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if item.get("type") == "function" else item
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "")
        if not name:
            continue
        tool: dict[str, Any] = {
            "name": name,
            "input_schema": function.get("parameters")
            or {"type": "object", "properties": {}},
        }
        description = function.get("description")
        if description:
            tool["description"] = str(description)
        tools.append(tool)
    return tools


def to_anthropic_tool_choice(
    choice: Any,
    *,
    has_tools: bool,
) -> dict[str, Any] | None:
    if not has_tools or choice is None:
        return None
    if isinstance(choice, str):
        lowered = choice.strip().lower()
        if lowered in {"auto", ""}:
            return {"type": "auto"}
        if lowered in {"required", "any"}:
            return {"type": "any"}
        if lowered in {"none", "off", "disabled"}:
            return {"type": "none"}
        return {"type": "auto"}
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            name = (choice.get("function") or {}).get("name")
            if name:
                return {"type": "tool", "name": str(name)}
        kind = str(choice.get("type") or "")
        if kind in {"auto", "any", "tool", "none"}:
            mapped = {"type": kind}
            if kind == "tool" and choice.get("name"):
                mapped["name"] = str(choice["name"])
            return mapped
    return {"type": "auto"}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def from_anthropic_response(response: Any) -> Any:
    """Return an OpenAI-shaped response object the agent already understands."""
    text_parts: list[str] = []
    tool_calls: list[Any] = []
    content = _get(response, "content", []) or []
    if isinstance(content, str):
        text_parts.append(content)
    else:
        for block in content:
            kind = _get(block, "type")
            if kind == "text":
                text_parts.append(str(_get(block, "text", "") or ""))
            elif kind == "tool_use":
                name = str(_get(block, "name", "") or "")
                if not name:
                    continue
                payload = _get(block, "input", {})
                tool_calls.append(
                    SimpleNamespace(
                        id=str(_get(block, "id", "") or f"toolu_{name}"),
                        type="function",
                        function=SimpleNamespace(
                            name=name,
                            arguments=json.dumps(
                                payload, ensure_ascii=False, default=str
                            ),
                        ),
                    )
                )

    usage = _get(response, "usage")
    if usage is not None:
        prompt_tokens = _get(usage, "input_tokens")
        completion_tokens = _get(usage, "output_tokens")
        usage = SimpleNamespace(
            prompt_tokens=int(prompt_tokens or 0)
            if prompt_tokens is not None
            else None,
            completion_tokens=int(completion_tokens or 0)
            if completion_tokens is not None
            else None,
            total_tokens=int(prompt_tokens or 0) + int(completion_tokens or 0),
        )

    stop_reason = _get(response, "stop_reason")
    finish_reason = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
    }.get(str(stop_reason or ""), str(stop_reason or "stop"))

    message = SimpleNamespace(
        role="assistant",
        content="".join(text_parts),
        tool_calls=tool_calls,
    )
    return SimpleNamespace(
        id=str(_get(response, "id", "") or ""),
        model=str(_get(response, "model", "") or ""),
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=usage,
    )



# --- prompt caching -------------------------------------------------------
#
# Claude only reuses a prompt prefix when the request marks it with
# ``cache_control``. Every turn resends ~30k tokens of system prompt and tool
# schemas, so marking them makes repeat turns (and every extra tool round in a
# turn) read that prefix from the cache instead of paying full price again.
# OpenAI-compatible gateways that proxy Claude (OpenRouter, Hack Club AI) take
# the marker on a message content part; other models never see it.

CACHE_CONTROL = {"type": "ephemeral"}


def wants_prompt_cache(model: str | None) -> bool:
    """True for Claude models, which need explicit cache breakpoints."""
    name = (model or "").lower()
    return "claude" in name or name.startswith("anthropic/")


def _marked_content(content: Any) -> Any:
    """Content with a cache breakpoint on its last text part, or None."""
    if isinstance(content, str):
        if not content:
            return None
        return [{"type": "text", "text": content, "cache_control": dict(CACHE_CONTROL)}]
    if isinstance(content, list):
        parts = [dict(part) if isinstance(part, dict) else part for part in content]
        for part in reversed(parts):
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                part["cache_control"] = dict(CACHE_CONTROL)
                return parts
    return None


def _anthropic_system_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """System prompt as Anthropic text blocks when any part asks to be cached.

    Returns None when nothing is marked, so the plain-string system prompt
    (what every existing gateway already accepts) stays the default.
    """
    blocks: list[dict[str, Any]] = []
    marked = False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            if content:
                blocks.append({"type": "text", "text": content})
            continue
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text":
                    continue
                if not part.get("text"):
                    continue
                block: dict[str, Any] = {"type": "text", "text": part["text"]}
                if part.get("cache_control"):
                    block["cache_control"] = part["cache_control"]
                    marked = True
                blocks.append(block)
    return blocks if marked else None


def with_prompt_cache(
    messages: list[dict[str, Any]], model: str | None
) -> list[dict[str, Any]]:
    """Copy of ``messages`` with cache breakpoints for Claude models.

    Two breakpoints: the first system message (the big, stable prompt) and the
    latest user message, so later tool rounds in the same turn also hit the
    cache. Anthropic allows four; the input list is never mutated.
    """
    if not wants_prompt_cache(model) or not messages:
        return messages
    out = list(messages)
    targets: list[int] = []
    for index, message in enumerate(out):
        if isinstance(message, dict) and message.get("role") == "system":
            targets.append(index)
            break
    for index in range(len(out) - 1, -1, -1):
        message = out[index]
        if isinstance(message, dict) and message.get("role") == "user":
            if index not in targets:
                targets.append(index)
            break
    for index in targets:
        marked = _marked_content(out[index].get("content"))
        if marked is not None:
            out[index] = {**out[index], "content": marked}
    return out

__all__ = [
    "CACHE_CONTROL",
    "PROVIDERS",
    "PROVIDER_ANTHROPIC",
    "PROVIDER_AUTO",
    "PROVIDER_OPENAI",
    "PROVIDER_OPTIONS",
    "AnthropicChatClient",
    "ChatClient",
    "OpenAIChatClient",
    "anthropic_base_url",
    "anthropic_messages_url",
    "detect_provider",
    "from_anthropic_response",
    "is_hackclub_ai",
    "is_transient_error",
    "make_chat_client",
    "normalize_provider",
    "to_anthropic_messages",
    "to_anthropic_tool_choice",
    "to_anthropic_tools",
    "wants_prompt_cache",
    "with_prompt_cache",
]
