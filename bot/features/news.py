"""Optional Hack Club news watcher (RSS, no key)."""

from __future__ import annotations

import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlparse

from bot.runtime import runtime
from bot.slack_api import _download_capped, post, post_ephemeral, public_http
from bot.utils.text import disarm_broadcasts, escape_mrkdwn

logger = logging.getLogger(__name__)

FEED_URL = "https://news.hackclub.com/feed.xml"
SEEN_KEY = "cache:hackclub_news_seen"
DEFAULT_INTERVAL = 900
MAX_FEED_BYTES = 2_000_000
# ElementTree still parses internal entity declarations, which are the basis
# of billion-laughs/quadratic-blowup attacks. An RSS feed never needs a DTD.
_FORBIDDEN_XML = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_last_check = 0.0


def _line(item: dict[str, str]) -> str:
    """One mrkdwn bullet; plain title when the feed gave no usable link."""
    link = item["link"]
    title = disarm_broadcasts(escape_mrkdwn(item["title"]))
    return f"• <{link}|{title}>" if link else f"• {title}"


def _parse_feed(content: bytes) -> list[dict[str, str]]:
    """Parse RSS bytes with size and DTD/entity guards."""
    if not content or len(content) > MAX_FEED_BYTES:
        logger.warning("hack club news feed is empty or too large (%s bytes)", len(content))
        return []
    if _FORBIDDEN_XML.search(content):
        logger.warning("refusing hack club news feed with a DTD or entity declaration")
        return []
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        logger.warning("hack club news feed is not valid XML", exc_info=True)
        return []
    items = []
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        title = (item.findtext("title") or "").strip()
        # link/title land in Slack mrkdwn as `<link|title>`; strip the
        # delimiters and only keep http(s) links so a hostile feed can't
        # break the formatting or smuggle in another link
        title = title.replace("<", "").replace(">", "").replace("|", "").strip()
        if link and urlparse(link).scheme not in {"http", "https"}:
            link = ""
        # the link lands inside `<link|title>` mrkdwn; delimiters would break
        # out of the link format
        link = link.replace("<", "").replace(">", "").replace("|", "")
        if guid and title:
            items.append({"guid": guid, "title": title, "link": link})
    return items


async def fetch_items() -> list[dict[str, str]]:
    try:
        async with public_http(
            timeout=10,
            follow_redirects=False,
            headers={"User-Agent": "chicen-nugget-bot"},
        ) as http:
            status, content, _headers = await _download_capped(
                http, FEED_URL, MAX_FEED_BYTES
            )
    except Exception:  # noqa: BLE001
        logger.warning("hack club news fetch failed", exc_info=True)
        return []
    if status != 200 or not content:
        logger.warning("hack club news feed returned HTTP %s", status)
        return []
    return _parse_feed(content)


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
    lines = [_line(item) for item in new[:3]]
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
        + "\n".join(_line(item) for item in new[:5]),
    )


__all__ = ["check", "cmd_news", "fetch_items", "tick"]
