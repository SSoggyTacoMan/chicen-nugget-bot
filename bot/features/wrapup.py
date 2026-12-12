"""Optional end-of-day DM: messages, commits, tasks and scrobbles.

Only numbers, never message content. The model can make it warm; the fallback is
plain facts so the job works with AI off.
"""

from __future__ import annotations

import logging
from datetime import datetime

import httpx

from bot import integrations, lastfm, message_stats
from bot.runtime import runtime
from bot.utils.text import escape_mrkdwn
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)


async def github_commits_today() -> tuple[int, list[str]] | None:
    settings = runtime.settings
    github = integrations.github_config(runtime.db, settings)
    username = str(github.get("username") or "").strip()
    token = str(github.get("token") or "").strip()
    if not username:
        return None
    day = datetime.now(tzinfo()).date().isoformat()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "chicen-nugget-bot"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=12, headers=headers) as http:
            response = await http.get(
                "https://api.github.com/search/commits",
                params={"q": f"author:{username} author-date:{day}", "per_page": 100},
            )
            if response.status_code != 200:
                logger.info("github commit search returned %s", response.status_code)
                return None
            data = response.json()
    except Exception:  # noqa: BLE001
        logger.warning("github commit search failed", exc_info=True)
        return None
    items = data.get("items") or []
    repos = sorted(
        {
            str((item.get("repository") or {}).get("full_name") or "")
            for item in items
            if (item.get("repository") or {}).get("full_name")
        }
    )
    try:
        total = int(data.get("total_count") or len(items))
    except (TypeError, ValueError):
        total = len(items)
    return total, repos


async def _facts() -> list[str]:
    facts: list[str] = []
    owner = runtime.settings.owner_user_id
    count = await message_stats.messages_sent_cached(message_stats.today())
    if count >= 0:
        facts.append(f"slack messages today: {count}")
        avg, samples = await message_stats.average_per_day(14)
        if avg is not None and samples:
            facts.append(f"his usual average is about {avg:.0f} slack messages a day")
    commits = await github_commits_today()
    if commits is not None:
        total, repos = commits
        line = f"github commits today: {total}"
        if repos:
            line += f" (in {', '.join(repos[:5])})"
        if total:
            facts.append(line)
    if runtime.db is not None and owner:
        try:
            tasks = runtime.db.list_tasks(owner)
            if tasks:
                facts.append(f"open tasks: {len(tasks)}")
        except Exception:  # noqa: BLE001
            logger.debug("could not count tasks for wrap-up", exc_info=True)
    tracks = await lastfm.scrobbles_today()
    if tracks is not None:
        facts.append(f"tracks played today: {tracks}")
    return facts


async def build_wrapup() -> str | None:
    facts = await _facts()
    if not facts:
        return None
    if getattr(runtime.settings, "ai_enabled", False) and runtime.agent is not None:
        text = await runtime.agent.complete(
            system=(
                "it's the end of the day. write one short DM to the owner in your own "
                "voice, 2-3 sentences max, using only these facts. be warm, not a report; "
                "mention the slack message count, and mention other numbers only when "
                "they are interesting. do not mention, remind about or draft their daily "
                "recap."
            ),
            text="facts:\n" + "\n".join(facts),
            max_tokens=200,
            temperature=0.6,
            user_id=runtime.settings.owner_user_id or None,
        )
        if text and text.strip():
            return text.strip()
    facts = [escape_mrkdwn(fact) for fact in facts]
    return "end of day:\n" + "\n".join(f"• {fact}" for fact in facts)


async def cmd_wrapup(ack, command, client) -> None:
    from bot.slack_api import post_ephemeral

    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != runtime.settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can trigger the wrap-up.")
        return
    text = await build_wrapup()
    await post_ephemeral(client, channel_id, user_id, text or "nothing to wrap up yet.")


__all__ = ["build_wrapup", "cmd_wrapup", "github_commits_today"]
