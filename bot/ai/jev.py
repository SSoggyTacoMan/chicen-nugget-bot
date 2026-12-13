"""Thin client for TypeSafe's Jev (System One) endpoint.

Jev does not write text. It reads a `state` and a map of questions and returns
a typed answer per question in one parallel pass, each with a probability.
That makes it the right tool for "should the bot do X?" decisions: no prompt
parsing, no truncated answers, no invented options.

Hack Club AI serves it at `<AI_BASE_URL>/jev/systemone` with model `jev-latest`.
When that fails, `ai_jev_fallback_models` are tried in order against the fallback
router's `/systemone` route (see `bot.ai.providers.jev_fallbacks`).
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from bot.config import Settings
from bot.utils.text import redact_error

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    """One typed answer from Jev."""

    type: str
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    confidence: float = 0.0
    probabilities: dict[str, float] = field(default_factory=dict)

    @property
    def probability(self) -> float:
        """Best single confidence number for this answer."""
        if self.type == "noul" and self.noul is not None:
            return self.noul
        return self.confidence


@dataclass(frozen=True)
class JevResult:
    """Answers plus what the call cost, so the gate can record usage."""

    answers: dict[str, Answer]
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


def parse_answers(payload: dict[str, Any] | None) -> dict[str, Answer]:
    """Turn a raw Jev response into Answer objects, skipping anything unexpected."""
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("answers")
    if not isinstance(raw, dict):
        return {}

    answers: dict[str, Answer] = {}
    for name, item in raw.items():
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        # NaN/inf from a buggy endpoint would compare unpredictably downstream;
        # drop non-finite numbers so the gate fails closed instead.
        probabilities = {
            str(key): float(value)
            for key, value in (item.get("probabilities") or {}).items()
            if isinstance(value, (int, float)) and math.isfinite(value)
        }
        if kind == "noul":
            value = item.get("noul")
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            answers[name] = Answer(
                type="noul",
                noul=float(value),
                confidence=float(value),
                probabilities=probabilities,
            )
        elif kind == "choice":
            chosen = item.get("choice")
            if not isinstance(chosen, str) or not chosen:
                continue
            confidence = float(item.get("confidence") or 0.0)
            if not math.isfinite(confidence):
                confidence = 0.0
            answers[name] = Answer(
                type="choice",
                choice=chosen,
                confidence=confidence,
                probabilities=probabilities,
            )
        elif kind == "score":
            value = item.get("score")
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            confidence = float(item.get("confidence") or 0.0)
            if not math.isfinite(confidence):
                confidence = 0.0
            answers[name] = Answer(
                type="score",
                score=float(value),
                confidence=confidence,
                probabilities=probabilities,
            )
    return answers


# Statuses that will not fix themselves in the next few seconds. Calling Jev
# again on every message just adds error rows to the Hack Club AI dashboard.
# 402 is "the TypeSafe org behind hacai has no credits", 401/403 a bad key.
# The pause is short on purpose: while Jev is out, public replies are held
# (the safety review fails closed), so the first call after the pause is the
# probe that brings everything back without anyone touching the bot.
_COOLDOWN_SECONDS: dict[int, float] = {
    400: 3600.0,  # unknown model / bad request: a config problem
    401: 300.0,
    402: 300.0,
    403: 300.0,
    404: 3600.0,
}
_RATE_LIMIT_DEFAULT = 60.0
_RATE_LIMIT_MAX = 900.0


def _cooldown_for(status: int, retry_after: str | None) -> float:
    """How long to stop calling Jev after this status; 0 means don't pause."""
    if status == 429:
        try:
            wait = float(retry_after) if retry_after else _RATE_LIMIT_DEFAULT
        except ValueError:
            wait = _RATE_LIMIT_DEFAULT
        return min(max(wait, 1.0), _RATE_LIMIT_MAX)
    return _COOLDOWN_SECONDS.get(status, 0.0)


# a fallback endpoint is owner-configured, but cap its response anyway
MAX_JEV_RESPONSE_BYTES = 1_000_000


@dataclass(frozen=True)
class _Target:
    url: str
    key: str
    model: str


class Jev:
    def __init__(
        self, settings: Settings, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.settings = settings
        self._clock = clock
        # Per-target pause so a dead HCAI does not stop the fallbacks.
        self._paused: dict[_Target, tuple[float, str]] = {}
        self._tripped: set[_Target] = set()

    @property
    def url(self) -> str:
        if self.settings.ai_jev_url:
            return self.settings.ai_jev_url.rstrip("/")
        return f"{self.settings.ai_base_url}/jev/systemone"

    def _targets(self) -> list[_Target]:
        from bot.ai.providers import jev_fallbacks
        from bot.runtime import runtime

        primary = _Target(self.url, self.settings.ai_api_key or "", self.settings.ai_gate_model)
        try:
            extra = [_Target(*t) for t in jev_fallbacks(self.settings, runtime.db)]
        except Exception:  # noqa: BLE001 - a bad fallback config must not break the primary
            logger.exception("jev fallback config unreadable; using the primary only")
            extra = []
        return [primary, *extra]

    def _pause_left(self, target: _Target) -> str:
        until, reason = self._paused.get(target, (0.0, ""))
        return reason if self._clock() < until else ""

    @property
    def paused_reason(self) -> str:
        """Why Jev is skipped right now, or "" while any target is callable."""
        targets = self._targets()
        reasons = [self._pause_left(t) for t in targets]
        return reasons[0] if all(reasons) else ""

    def _pause(self, target: _Target, status: int, retry_after: str | None, detail: str) -> None:
        seconds = _cooldown_for(status, retry_after)
        if seconds <= 0:
            return
        # detail is the provider's raw response body; it can echo request
        # content, so redact key-shaped strings before it is stored or shown
        reason = f"jev {target.model} returned {status}: {redact_error(str(detail), 160)}"
        self._paused[target] = (self._clock() + seconds, reason)
        self._tripped.add(target)
        logger.warning("%s; skipping it for %.0fs", reason, seconds)

    async def ask(
        self,
        *,
        state: str,
        questions: dict[str, dict[str, Any]],
        timeout: float | None = None,
    ) -> JevResult | None:
        """Ask Jev every question at once. Returns None when every target fails."""
        live = [t for t in self._targets() if not self._pause_left(t)]
        if not live:
            logger.debug("jev paused: every target is cooling down")
            return None
        # The gate wraps this call in one timeout: half for the primary, the
        # rest split between fallbacks, so the whole chain fits inside it.
        total = timeout or self.settings.ai_gate_timeout
        fallbacks = [t for t in live if t.url != self.url]
        for target in live:
            if len(live) == 1:
                share = total
            elif target.url == self.url:
                share = total / 2
            else:
                share = total / 2 / len(fallbacks)
            result = await self._ask_one(target, state, questions, share)
            if result is not None:
                if target.url != self.url:
                    logger.warning("jev answered via fallback %s", target.model)
                return result
        return None

    async def _ask_one(
        self,
        target: _Target,
        state: str,
        questions: dict[str, dict[str, Any]],
        timeout: float,
    ) -> JevResult | None:
        body = {"model": target.model, "state": state, "questions": questions}
        headers = {
            "Authorization": f"Bearer {target.key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                # stream the POST so a hostile fallback cannot make the bot
                # buffer an unbounded body
                async with client.stream(
                    "POST", target.url, headers=headers, json=body
                ) as response:
                    status = response.status_code
                    retry_after = response.headers.get("retry-after")
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_JEV_RESPONSE_BYTES:
                            break
            text = bytes(buf).decode("utf-8", errors="replace")
            if status != 200:
                if _cooldown_for(status, None) > 0:
                    self._pause(target, status, retry_after, text)
                else:
                    logger.warning(
                        "jev %s returned %s: %s",
                        target.model,
                        status,
                        redact_error(text, 200),
                    )
                return None
            payload = json.loads(text) if text else {}
            if target in self._tripped:
                self._tripped.discard(target)
                self._paused.pop(target, None)
                logger.warning("jev %s answered again", target.model)
            usage = payload.get("usage") or {}
            return JevResult(
                answers=parse_answers(payload),
                model=str(payload.get("model") or target.model),
                prompt_tokens=_as_int(usage.get("input_tokens")),
                completion_tokens=_as_int(usage.get("output_tokens")),
            )
        except Exception as exc:  # noqa: BLE001 - callers fail closed
            logger.warning("jev %s request failed: %s", target.model, redact_error(str(exc), 160))
            return None


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


__all__ = ["Answer", "Jev", "JevResult", "parse_answers"]
