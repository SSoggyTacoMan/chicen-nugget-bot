"""Sentry initialization for the bot process.

Everything is opt-in through environment variables. Without ``SENTRY_DSN`` this
module is a no-op, so tests and local runs without a Sentry project keep working.
"""

from __future__ import annotations

import logging
import os
from typing import Any

try:
    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
except ImportError:  # optional in test/CI environments without the dependency
    sentry_sdk = None
    AsyncioIntegration = None
    LoggingIntegration = None

from bot.logging_setup import _RedactSecretsFilter
from bot.utils.text import redact_secrets


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not 0.0 <= value <= 1.0:
        return default
    return value


def _redact_text(value: Any) -> Any:
    return redact_secrets(value) if isinstance(value, str) else value


def _redact_event(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Apply the same token redaction the local log handlers use."""
    if isinstance(event.get("message"), str):
        event["message"] = _redact_text(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            if isinstance(logentry.get(key), str):
                logentry[key] = _redact_text(logentry[key])
    exception = event.get("exception")
    if isinstance(exception, dict):
        for value in exception.get("values", []):
            if isinstance(value, dict) and isinstance(value.get("value"), str):
                value["value"] = _redact_text(value["value"])
    for breadcrumb in event.get("breadcrumbs", {}).get("values", []):
        if isinstance(breadcrumb, dict) and isinstance(breadcrumb.get("message"), str):
            breadcrumb["message"] = _redact_text(breadcrumb["message"])
    return event


def init_sentry() -> bool:
    """Initialize Sentry from the environment. Returns True when enabled."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn or sentry_sdk is None:
        return False

    environment = os.getenv("SENTRY_ENVIRONMENT", "").strip() or "production"
    local = environment.lower() in {"development", "dev", "local", "test"}
    traces_sample_rate = _env_float(
        "SENTRY_TRACES_SAMPLE_RATE", 1.0 if local else 0.1
    )

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=os.getenv("SENTRY_RELEASE", "").strip() or None,
        data_collection={"user_info": False},
        traces_sample_rate=traces_sample_rate,
        integrations=[
            AsyncioIntegration(),
            LoggingIntegration(),
        ],
        before_send=_redact_event,
    )

    # The Sentry logging handlers sit beside the bot's own handlers, so give
    # them the same secret-redaction backstop.
    for handler in logging.getLogger().handlers:
        if handler.__class__.__module__.startswith("sentry_sdk"):
            handler.addFilter(_RedactSecretsFilter())
    return True
