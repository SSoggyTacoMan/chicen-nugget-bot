"""Provider configuration for the main and fallback chat endpoints.

Both endpoints can speak either the OpenAI chat-completions API or the
Anthropic Messages API. ``AI_PROVIDER`` / ``AI_ROUTER_PROVIDER`` can force a
protocol; ``auto`` (the default) detects it from the base URL. 9router,
LiteLLM, OpenRouter, a local llama.cpp server, the Claude API, z.ai and other
Anthropic-compatible gateways all work.
"""

from __future__ import annotations

import re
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


@dataclass(frozen=True)
class FallbackProvider:
    base_url: str
    api_key: str
    models: tuple[str, ...]
    provider: str = PROVIDER_OPENAI
    supports_tools: bool = False

    @property
    def model(self) -> str:
        """First model in the ordered list, for logs and one-line status."""
        return self.models[0] if self.models else ""


def parse_models(value: str | None) -> tuple[str, ...]:
    """Accept comma or newline separated models, preserving order."""
    if not value:
        return ()
    parts = re.split(r"[,\n]+", value)
    models: list[str] = []
    for part in parts:
        model = part.strip()
        if model and model not in models:
            models.append(model)
    return tuple(models)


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
    )


def describe_provider(provider: str) -> str:
    """Short human label for status/doctor output."""
    return {
        PROVIDER_ANTHROPIC: "anthropic-compatible",
        PROVIDER_OPENAI: "openai-compatible",
    }.get(provider, "auto")


__all__ = [
    "DEFAULT_MODELS",
    "FallbackProvider",
    "describe_provider",
    "fallback_provider",
    "main_provider",
    "parse_models",
]
