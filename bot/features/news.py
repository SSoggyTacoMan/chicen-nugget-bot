"""Optional Hack Club news watcher (RSS, no key)."""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral

logger = logging.getLogger(__name__)

FEED_URL = "https://news.hackclub.com/feed.xml"
SEEN_KEY = "cache:hackclub_news_seen"
DEFAULT_INTERVAL = 900
_last_check = 0.0


async def fetch_items() -> list[dict[str, str]]:
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            response = await http.get(FEED_URL)
            response.raise_for_status()
            root = ET.fromstring(response.content)
    except Exception:  # noqa: BLE001
        logger.warning("hack club news fetch failed", exc_info=True)
        return []
    items = []
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        title = (item.findtext("title") or "").strip()
        if guid and title:
            items.append({"guid": guid, "title": title, "link": link})
    return items


async def check() -> list[dict[str, str]]:
    db = runtime.db
    if db is None:
        return []
    items = await fetch_items()
    if not items:
        return []
    raw = db.kv_get(SEEN_KEY)
    if raw is None:
        db.kv_set(SEEN_KEY, json.dumps([item["guid"] for item in items]))
        return []
    try:
        seen = set(json.loads(raw))
    except (TypeError, ValueError):
        seen = set()
    new = [item for item in items if item["guid"] not in seen]
    if new:
        db.kv_set(SEEN_KEY, json.dumps(sorted(seen | {item["guid"] for item in new})))
    return new


async def tick() -> None:
    global _last_check
    db = runtime.db
    if db is None or not _enabled(db):
        return
    try:
        interval = max(120, int(db.kv_get("config:news_interval") or DEFAULT_INTERVAL))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    now = time.monotonic()
    if now - _last_check < interval:
        return
    _last_check = now
    new = await check()
    if not new:
        return
    owner = getattr(runtime.settings, "owner_user_id", "")
    if not owner:
        return
    client = runtime.user_client or runtime.client
    lines = [f"• <{item['link']}|{item['title']}>" for item in new[:3]]
    more = f"\n_(+{len(new) - 3} more)_" if len(new) > 3 else ""
    await post(
        client,
        owner,
        "new on hack club news:\n" + "\n".join(lines) + more,
    )


def _enabled(db: Any) -> bool:
    return str(db.kv_get("config:news") or "").strip().lower() in {"1", "true", "on", "yes"}


async def cmd_news(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can check the news watcher.")
        return
    new = await check()
    if not new:
        await post_ephemeral(client, channel_id, user_id, "no new hack club news.")
        return
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "new on hack club news:\n"
        + "\n".join(f"• <{item['link']}|{item['title']}>" for item in new[:5]),
    )


__all__ = ["check", "cmd_news", "fetch_items", "tick"]
