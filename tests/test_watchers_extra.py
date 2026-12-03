import asyncio
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import hackatime_watch, news


def _db(tmp_path):
    db = Database(str(tmp_path / "watch.db"))
    db.init()
    return db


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
