"""Thin client for TypeSafe's Jev (System One) endpoint.

Jev does not write text. It reads a `state` and a map of questions and returns
a typed answer per question in one parallel pass, each with a probability.
That makes it the right tool for "should the bot do X?" decisions: no prompt
parsing, no truncated answers, no invented options.

Hack Club AI serves it at `<AI_BASE_URL>/jev/systemone` with model `jev-latest`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from bot.config import Settings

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
        probabilities = {
            str(key): float(value)
            for key, value in (item.get("probabilities") or {}).items()
            if isinstance(value, (int, float))
        }
        if kind == "noul":
            value = item.get("noul")
            if not isinstance(value, (int, float)):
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
            answers[name] = Answer(
                type="choice",
                choice=chosen,
                confidence=float(item.get("confidence") or 0.0),
                probabilities=probabilities,
            )
        elif kind == "score":
            value = item.get("score")
            if not isinstance(value, (int, float)):
                continue
            answers[name] = Answer(
                type="score",
                score=float(value),
                confidence=float(item.get("confidence") or 0.0),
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


class Jev:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self._clock = clock
        self._paused_until = 0.0
        self._pause_reason = ""
        self._tripped = False

    @property
    def paused_reason(self) -> str:
        """Why Jev is being skipped right now, or "" when it is callable."""
        return self._pause_reason if self._clock() < self._paused_until else ""

    def _pause(self, status: int, retry_after: str | None, detail: str) -> None:
        seconds = _cooldown_for(status, retry_after)
        if seconds <= 0:
            return
        self._paused_until = self._clock() + seconds
        self._pause_reason = f"jev returned {status}: {detail[:160]}"
        self._tripped = True
        logger.warning(
            "%s; skipping jev for %.0fs (gate fails closed meanwhile)",
            self._pause_reason,
            seconds,
        )

    @property
    def url(self) -> str:
        if self.settings.ai_jev_url:
            return self.settings.ai_jev_url.rstrip("/")
        return f"{self.settings.ai_base_url}/jev/systemone"

    async def ask(
        self,
        *,
        state: str,
        questions: dict[str, dict[str, Any]],
        timeout: float | None = None,
    ) -> JevResult | None:
        """Ask Jev every question at once. Returns None on any failure."""
        if self.paused_reason:
            logger.debug("jev paused: %s", self._pause_reason)
            return None
        body = {
            "model": self.settings.ai_gate_model,
            "state": state,
            "questions": questions,
        }
        headers = {
            "Authorization": f"Bearer {self.settings.ai_api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=timeout or self.settings.ai_gate_timeout) as client:
                response = await client.post(self.url, headers=headers, json=body)
            if response.status_code != 200:
                if _cooldown_for(response.status_code, None) > 0:
                    self._pause(
                        response.status_code,
                        response.headers.get("retry-after"),
                        response.text,
                    )
                else:
                    logger.warning(
                        "jev returned %s: %s", response.status_code, response.text[:200]
                    )
                return None
            payload = response.json()
            if self._tripped:
                self._tripped = False
                self._pause_reason = ""
                logger.warning(
                    "jev answered again; the gate and public safety review are back"
                )
            usage = payload.get("usage") or {}
            return JevResult(
                answers=parse_answers(payload),
                model=str(payload.get("model") or self.settings.ai_gate_model),
                prompt_tokens=_as_int(usage.get("input_tokens")),
                completion_tokens=_as_int(usage.get("output_tokens")),
            )
        except Exception as exc:  # noqa: BLE001 - callers fail closed
            logger.warning("jev request failed: %s", exc)
            return None


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


__all__ = ["Answer", "Jev", "JevResult", "parse_answers"]
