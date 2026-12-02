import asyncio
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from bot import message_stats
from bot.db import Database
from bot.features import recaps
from bot.runtime import runtime
from bot.utils.tz import tzinfo


def _db(tmp_path):
    db = Database(str(tmp_path / "messages.db"))
    db.init()
    return db


def _settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
    settings.admin_private_access = False
    return settings


def test_message_count_uses_search_total_only():
    async def main():
        client = AsyncMock()
        client.search_messages.return_value = {"ok": True, "messages": {"total": 42}}
        count = await message_stats.messages_sent_on(
            date(2026, 12, 1), user_id="U1", client=client
        )
        assert count == 42
        assert client.search_messages.await_args.kwargs["query"] == "from:<@U1> on:2026-12-01"
        assert client.search_messages.await_args.kwargs["count"] == 1

        client.search_messages.side_effect = RuntimeError("search down")
        assert await message_stats.messages_sent_on(
            date(2026, 12, 1), user_id="U1", client=client
        ) == -1

    asyncio.run(main())


def test_finished_days_are_cached(tmp_path):
    async def main():
        db = _db(tmp_path)
        settings = _settings()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            day = message_stats.today() - timedelta(days=1)
            db.set_message_count("U_OWNER", day.isoformat(), 17)
            client = AsyncMock()
            assert await message_stats.messages_sent_cached(day, client=client) == 17
            client.search_messages.assert_not_awaited()

            avg, samples = await message_stats.average_per_day(
                days=3, end_day=message_stats.today()
            )
            assert samples >= 1
            assert avg is not None
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_late_message_is_filed_under_yesterday():
    tz = tzinfo()
    late = datetime(2026, 12, 2, 2, 30, tzinfo=tz).timestamp()
    noon = datetime(2026, 12, 2, 12, 30, tzinfo=tz).timestamp()
    assert message_stats.day_for_ts(late) == date(2026, 12, 1)
    assert message_stats.day_for_ts(noon) == date(2026, 12, 2)
    assert message_stats.parse_day("yesterday") == message_stats.today() - timedelta(days=1)
    assert message_stats.parse_day("not-a-day") is None


def test_format_stats_reports_average():
    async def main():
        with patch.object(message_stats, "messages_sent_cached", AsyncMock(return_value=42)), \
             patch.object(message_stats, "average_per_day", AsyncMock(return_value=(35.5, 14))):
            text = await message_stats.format_stats(days=14)
        assert "sent: *42*" in text
        assert "14-day average: *36/day*" in text
        assert "14 days counted" in text

    asyncio.run(main())


def test_message_stats_tool_is_private():
    async def main():
        from bot.ai.tools import Toolbox, ToolContext

        box = Toolbox(MagicMock())
        guest_settings = MagicMock()
        guest_settings.is_admin.return_value = False
        guest_settings.admin_private_access = False
        guest = ToolContext(
            db=MagicMock(),
            settings=guest_settings,
            client=AsyncMock(),
            user_client=None,
            bot_user_id="U_BOT",
            user_id="U1",
            channel_id="C1",
            thread_ts=None,
            is_dm=False,
            is_owner=False,
            is_admin=False,
        )
        assert "only the owner" in await box.execute("message_stats", {}, guest)

        owner = ToolContext(
            db=MagicMock(),
            settings=MagicMock(),
            client=AsyncMock(),
            user_client=None,
            bot_user_id="U_BOT",
            user_id="U_OWNER",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
            is_owner=True,
            is_admin=True,
        )
        with patch.object(message_stats, "format_stats", AsyncMock(return_value="stats")):
            assert await box.execute("message_stats", {"day": "today"}, owner) == "stats"

    asyncio.run(main())


def test_messages_command_is_owner_only(tmp_path):
    from bot.features.message_stats import cmd_messages

    settings = _settings()
    old = runtime.settings
    runtime.settings = settings
    try:
        client = AsyncMock()
        asyncio.run(
            cmd_messages(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "today"},
                client,
            )
        )
        assert "only the owner" in client.chat_postEphemeral.await_args.kwargs["text"]

        client.reset_mock()
        with patch.object(message_stats, "format_stats", AsyncMock(return_value="stats")):
            asyncio.run(
                cmd_messages(
                    AsyncMock(),
                    {"user_id": "U_OWNER", "channel_id": "D1", "text": "today"},
                    client,
                )
            )
        assert client.chat_postEphemeral.await_args.kwargs["text"] == "stats"
    finally:
        runtime.settings = old


def test_recap_suffix_uses_the_day_the_recap_is_about():
    async def main():
        with patch.object(message_stats, "day_for_ts", return_value=date(2026, 12, 1)), \
             patch.object(message_stats, "messages_sent_cached", AsyncMock(return_value=9)):
            suffix = await recaps.recap_message_count("123.456")
        assert "9" in suffix
        assert "messages" in suffix

    asyncio.run(main())
