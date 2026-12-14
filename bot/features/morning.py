"""Optional morning DM: named days, holidays, weather and one headline."""

from __future__ import annotations

import logging

import httpx

from bot import almanac, weather
from bot.runtime import runtime
from bot.utils.text import disarm_broadcasts, disarm_mentions, escape_mrkdwn

logger = logging.getLogger(__name__)


async def _news_line() -> str | None:
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            top = await http.get("https://hacker-news.firebaseio.com/v0/topstories.json")
            top.raise_for_status()
            ids = (top.json() or [])[:1]
            if not ids:
                return None
            item = await http.get(
                f"https://hacker-news.firebaseio.com/v0/item/{ids[0]}.json"
            )
            item.raise_for_status()
            data = item.json() or {}
    except Exception:  # noqa: BLE001
        logger.debug("morning news failed", exc_info=True)
        return None
    title = str(data.get("title") or "").strip()
    return title or None


def _holiday_country() -> str:
    override = runtime.db.kv_get("config:holiday_country") if runtime.db else None
    value = str(override or "US").strip().upper()
    return value if len(value) == 2 and value.isalpha() else "US"


async def build_morning() -> str | None:
    facts: list[str] = []
    fun = await almanac.fun_days_today()
    if fun:
        facts.append("named days today: " + ", ".join(fun[:3]))
    holidays = await almanac.public_holidays_today(_holiday_country())
    if holidays:
        facts.append("public holiday: " + ", ".join(holidays[:3]))
    forecast = await weather.line()
    if forecast:
        facts.append("weather: " + forecast)
    news = await _news_line()
    if news:
        facts.append("one headline: " + news)

    if not facts:
        return None
    # facts come from external APIs; escape them so a hostile headline can't
    # inject mentions/links into the digest
    facts = [escape_mrkdwn(fact) for fact in facts]
    if getattr(runtime.settings, "ai_enabled", False) and runtime.agent is not None:
        text = await runtime.agent.complete(
            system=(
                "write one short morning DM to the owner in your own voice, 1-2 "
                "sentences. use only the facts below. mention a named day or public "
                "holiday if there is one; mention the weather or headline only if it "
                "is actually useful. be warm, not a report. no greeting boilerplate."
            ),
            text="facts:\n" + "\n".join(facts),
            max_tokens=180,
            temperature=0.6,
            user_id=runtime.settings.owner_user_id or None,
        )
        if text and text.strip():
            return disarm_mentions(disarm_broadcasts(text.strip()), keep_links=False)
    return "morning:\n" + "\n".join(f"• {fact}" for fact in facts)


async def cmd_morning(ack, command, client) -> None:
    from bot.slack_api import post_ephemeral

    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != runtime.settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can trigger the morning DM.")
        return
    text = await build_morning()
    await post_ephemeral(client, channel_id, user_id, text or "nothing for the morning yet.")


__all__ = ["build_morning", "cmd_morning"]
