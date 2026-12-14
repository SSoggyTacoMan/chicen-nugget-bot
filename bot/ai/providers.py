"""Provider configuration for the main and fallback chat endpoints.

Both endpoints can speak either the OpenAI chat-completions API or the
Anthropic Messages API. ``AI_PROVIDER`` / ``AI_ROUTER_PROVIDER`` can force a
protocol; ``auto`` (the default) detects it from the base URL. 9router,
LiteLLM, OpenRouter, a local llama.cpp server, the Claude API, z.ai and other
Anthropic-compatible gateways all work.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass

from bot.ai.llm import (
    PROVIDER_ANTHROPIC,
    PROVIDER_AUTO,
    PROVIDER_OPENAI,
    detect_provider,
)
from bot.config import Settings
from bot.db import Database

DEFAULT_MODELS: tuple[str, ...] = ()


_TOOL_ON = {"1", "true", "yes", "y", "on", "enable", "enabled"}
_TOOL_OFF = {"0", "false", "no", "n", "off", "disable", "disabled"}


@dataclass(frozen=True)
class FallbackProvider:
    base_url: str
    api_key: str
    models: tuple[str, ...]
    provider: str = PROVIDER_OPENAI
    supports_tools: bool = False
    tool_policy: tuple[tuple[str, bool], ...] = ()

    @property
    def model(self) -> str:
        """First model in the ordered list, for logs and one-line status."""
        return self.models[0] if self.models else ""

    def supports_tools_for(self, model: str) -> bool:
        """Whether this model gets tools.

        ``supports_tools`` is the provider-wide default. Entries in
        ``tool_policy`` override it per model; later entries win, and ``*``
        wildcards are allowed (for example ``deepseek/*=off``).
        """
        name = (model or "").strip().lower()
        for pattern, enabled in reversed(self.tool_policy):
            if pattern and fnmatch.fnmatchcase(name, pattern.lower()):
                return enabled
        return self.supports_tools


# A pasted list can name dozens of models; each fallback model is a sequential
# API attempt inside one turn, so the chain is capped.
MAX_MODELS = 8


def parse_models(value: str | None) -> tuple[str, ...]:
    """Accept comma or newline separated models, preserving order."""
    if not value:
        return ()
    parts = re.split(r"[,\n]+", value)
    models: list[str] = []
    for part in parts:
        model = part.strip()[:200]
        if model and model not in models:
            models.append(model)
            if len(models) >= MAX_MODELS:
                break
    return tuple(models)


def parse_tool_policy(value: str | None) -> tuple[tuple[str, bool], ...]:
    """Parse ``model=on,model=off`` pairs, preserving order.

    Malformed entries are ignored so a bad env var cannot stop startup.
    Use ``normalize_tool_policy`` when writing config from chat.
    """
    if not value:
        return ()
    policy: list[tuple[str, bool]] = []
    for match in re.finditer(r"([^\s,=]+)\s*=\s*([A-Za-z0-9]+)", value):
        model = match.group(1).strip()
        flag = match.group(2).strip().lower()
        if not model:
            continue
        if flag in _TOOL_ON:
            policy.append((model, True))
        elif flag in _TOOL_OFF:
            policy.append((model, False))
    return tuple(policy)


def normalize_tool_policy(value: str | None) -> str:
    """Canonical ``model=on`` string for storage and display."""
    return ",".join(
        f"{model}={'on' if enabled else 'off'}"
        for model, enabled in parse_tool_policy(value)
    )


def _model_tokens(text: str) -> list[str]:
    return [part for part in re.split(r"[^a-z0-9]+", text.lower()) if part]


def _token_matches(token: str, model_tokens: list[str], blob: str) -> bool:
    if len(token) == 1 and token.isdigit():
        return token in blob
    return any(token in candidate or candidate in token for candidate in model_tokens)


def resolve_models(query: str, models: Iterable[str]) -> tuple[str, ...]:
    """Match casual model wording to the configured model ids.

    ``"deepseek 4.1 flash free"`` resolves to
    ``deepseek/deepseek-v4.1-flash:free``, while ``"deepseek"`` resolves to
    every configured ``deepseek/*`` model. Words that don't appear in any
    configured model (``fallback``, ``9router``, ...) are ignored, so a whole
    sentence works too. Returns the best-scoring ties.
    """
    options = tuple(models)
    if not query.strip() or not options:
        return ()
    lowered = {model.lower(): model for model in options}
    exact: list[str] = []
    for part in re.split(r"[,\n]+", query):
        candidate = part.strip().lower()
        if candidate in lowered and lowered[candidate] not in exact:
            exact.append(lowered[candidate])
    if exact:
        return tuple(exact)

    query_tokens = _model_tokens(query)
    prepared = [(model, _model_tokens(model)) for model in options]
    relevant = [
        token
        for token in query_tokens
        if any(
            _token_matches(token, model_tokens, "".join(model_tokens))
            for _, model_tokens in prepared
        )
    ]
    if not relevant:
        return ()

    scored: list[tuple[float, str]] = []
    for model, model_tokens in prepared:
        blob = "".join(model_tokens)
        matched = sum(
            1 for token in relevant if _token_matches(token, model_tokens, blob)
        )
        scored.append((matched / len(relevant), model))
    best = max(score for score, _ in scored)
    if best < 0.6:
        return ()
    return tuple(model for score, model in scored if score == best)


def only_tools_policy(
    query: str, models: Iterable[str]
) -> tuple[str, tuple[str, ...]]:
    """Policy where only the models matching ``query`` get tools.

    Returns ``("", ())`` when nothing matches. The leading ``*=off`` keeps
    models added later off too; the explicit ``=on`` entries win because
    later policy entries take precedence.
    """
    options = tuple(models)
    matched = resolve_models(query, options)
    if not matched:
        return "", ()
    policy = ",".join(["*=off", *(f"{model}=on" for model in matched)])
    return policy, matched


def _text(settings: Settings, name: str, default: str = "") -> str:
    value = getattr(settings, name, None)
    return value.strip() if isinstance(value, str) and value.strip() else default


def _models(settings: Settings, name: str) -> tuple[str, ...]:
    value = getattr(settings, name, None)
    if isinstance(value, str):
        return parse_models(value)
    if isinstance(value, (tuple, list)):
        return tuple(
            str(item).strip() for item in value if str(item).strip()
        )
    return ()


def _raw(db: Database | None, key: str) -> str:
    value = db.kv_get(f"config:{key}") if db else None
    return value.strip() if isinstance(value, str) else ""


def _flag(settings: Settings, db: Database | None, name: str) -> bool:
    raw = db.kv_get(f"config:{name}") if db else None
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
    value = getattr(settings, name, False)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def main_provider(settings: Settings, db: Database | None = None) -> str:
    """Effective protocol for ``AI_BASE_URL``, with runtime overrides."""
    configured = _raw(db, "ai_provider") or _text(settings, "ai_provider", PROVIDER_AUTO)
    return detect_provider(configured, settings.ai_base_url)


def fallback_provider(
    settings: Settings, db: Database | None = None
) -> FallbackProvider | None:
    """Effective fallback, with SQLite overrides taking priority."""

    base_url = _raw(db, "ai_router_base_url") or _text(settings, "ai_router_base_url")
    api_key = _raw(db, "ai_router_api_key") or _text(settings, "ai_router_api_key")
    configured = parse_models(_raw(db, "ai_router_models"))
    if not configured:
        configured = parse_models(_raw(db, "ai_router_model"))
    if not configured:
        configured = _models(settings, "ai_router_models")
    if not configured:
        configured = _models(settings, "ai_router_model")
    if not configured:
        configured = DEFAULT_MODELS
    if not base_url or not api_key or not configured:
        return None
    provider = detect_provider(
        _raw(db, "ai_router_provider")
        or _text(settings, "ai_router_provider", PROVIDER_AUTO),
        base_url,
    )
    return FallbackProvider(
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        models=configured,
        provider=provider,
        supports_tools=_flag(settings, db, "ai_router_supports_tools"),
        tool_policy=parse_tool_policy(
            _raw(db, "ai_router_model_tools")
            or _text(settings, "ai_router_model_tools")
        ),
    )


# Jev decision models on the fallback router (9router): OpenCode's free one,
# then OpenRouter's. Tried in order when the main Jev endpoint fails.
DEFAULT_JEV_FALLBACKS = ("oc/jev-1.13-free", "openrouter/typesafe/jev-1.13")


def jev_fallbacks(
    settings: Settings, db: Database | None = None
) -> list[tuple[str, str, str]]:
    """``(url, api_key, model)`` per Jev fallback, from the fallback router.

    Uses the same router URL and key as ``fallback_provider``; only the model
    list is separate (``ai_jev_fallback_models``, ``none`` turns it off).
    """
    base_url = _raw(db, "ai_router_base_url") or _text(settings, "ai_router_base_url")
    api_key = _raw(db, "ai_router_api_key") or _text(settings, "ai_router_api_key")
    if not base_url or not api_key:
        return []
    raw = _raw(db, "ai_jev_fallback_models")
    if raw.lower() == "skip":
        return []
    models = (
        parse_models(raw)
        or _models(settings, "ai_jev_fallback_models")
        or DEFAULT_JEV_FALLBACKS
    )
    url = f"{base_url.rstrip('/')}/systemone"
    return [(url, api_key, model) for model in models]


def describe_provider(provider: str) -> str:
    """Short human label for status/doctor output."""
    return {
        PROVIDER_ANTHROPIC: "anthropic-compatible",
        PROVIDER_OPENAI: "openai-compatible",
    }.get(provider, "auto")


__all__ = [
    "DEFAULT_JEV_FALLBACKS",
    "DEFAULT_MODELS",
    "FallbackProvider",
    "describe_provider",
    "fallback_provider",
    "jev_fallbacks",
    "main_provider",
    "normalize_tool_policy",
    "only_tools_policy",
    "parse_models",
    "parse_tool_policy",
    "resolve_models",
]
