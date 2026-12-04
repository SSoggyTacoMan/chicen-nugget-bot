import asyncio
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import hackatime_watch, news


def _db(tmp_path):
    db = Database(str(tmp_path / "watch.db"))
    db.init()
    return db


def test_news_feed_rejects_dtd_and_oversized_payloads():
    item = (
        b"<rss><channel><item><title>Hello</title>"
        b"<link>https://example.com/post</link><guid>post-1</guid>"
        b"</item></channel></rss>"
    )
    assert news._parse_feed(item) == [
        {
            "guid": "post-1",
            "title": "Hello",
            "link": "https://example.com/post",
        }
    ]

    # A DTD can declare entities that expand exponentially while parsing.
    dtd = (
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY lol "lol">]>'
        + item
    )
    assert news._parse_feed(dtd) == []
    assert news._parse_feed(b"x" * (news.MAX_FEED_BYTES + 1)) == []
    assert news._parse_feed(b"not xml") == []


def test_news_baselines_then_reports_new(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (news.runtime.db,)
        news.runtime.db = db
        try:
            first = [{"guid": "a", "title": "A", "link": "https://example.com/a"}]
            with patch.object(news, "fetch_items", AsyncMock(return_value=first)):
                assert await news.check() == []
            second = first + [{"guid": "b", "title": "B", "link": "https://example.com/b"}]
            with patch.object(news, "fetch_items", AsyncMock(return_value=second)):
                assert [item["guid"] for item in await news.check()] == ["b"]
        finally:
            news.runtime.db = old[0]

    asyncio.run(main())


def test_hackatime_hour_milestone(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (hackatime_watch.runtime.db,)
        hackatime_watch.runtime.db = db
        try:
            with patch.object(hackatime_watch, "total_seconds", AsyncMock(return_value=3600 * 10 + 5)):
                assert await hackatime_watch.check() is None
            with patch.object(hackatime_watch, "total_seconds", AsyncMock(return_value=3600 * 11 + 5)):
                assert await hackatime_watch.check() == 11
        finally:
            hackatime_watch.runtime.db = old[0]

    asyncio.run(main())
