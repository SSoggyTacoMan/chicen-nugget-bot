import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.features.progress import (
    ProgressReporter,
    progress_enabled,
    progress_label,
)


def test_progress_labels_are_human():
    assert progress_label("search_slack") == "searching Slack"
    assert progress_label("fetch_url") == "reading a page"
    assert progress_label("mcp__github__list_issues") == "calling a connected tool"
    assert progress_label("what_is_this") == "working on it"


def test_progress_disabled_for_ambient_and_setting():
    db = MagicMock()
    db.kv_get.return_value = None
    assert progress_enabled(MagicMock(), db, "mention") is True
    assert progress_enabled(MagicMock(), db, "ambient") is False
    db.kv_get.return_value = "false"
    assert progress_enabled(MagicMock(), db, "dm") is False
    db.kv_get.return_value = "true"
    assert progress_enabled(MagicMock(), db, "dm") is True


def test_reporter_posts_updates_and_deletes():
    async def main():
        client = AsyncMock()
        client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.1"})
        reporter = ProgressReporter(client, "C1", "1.2", delay=0)
        reporter.start()
        await reporter.step("searching Slack")
        for _ in range(5):
            await asyncio.sleep(0)
        reporter._last_update = 0.0  # simulate the throttle window passing
        await reporter.step("reading a page")
        await reporter.finish()

        client.chat_postMessage.assert_awaited_once()
        client.chat_update.assert_awaited_once()
        client.chat_delete.assert_awaited_once()
        assert "reading a page" in client.chat_update.await_args.kwargs["text"]

    asyncio.run(main())


def test_reporter_throttles_rapid_status_updates():
    async def main():
        client = AsyncMock()
        client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.1"})
        reporter = ProgressReporter(client, "C1", "1.2", delay=0)
        reporter.start()
        await reporter.step("searching Slack")
        for _ in range(5):
            await asyncio.sleep(0)
        assert reporter._message_ts == "9.1"
        # first update once the message exists goes through...
        await reporter.step("reading a page")
        assert client.chat_update.await_count == 1
        # ...but rapid follow-ups inside the 2s window only move the label
        await reporter.step("calling a tool")
        await reporter.step("one more thing")
        assert client.chat_update.await_count == 1
        assert reporter._label == "one more thing"
        # once the window passes the pending label is posted
        reporter._last_update = 0.0
        await reporter.step("calling a tool")
        assert client.chat_update.await_count == 2
        assert "calling a tool" in client.chat_update.await_args.kwargs["text"]
        await reporter.finish()

        client.chat_postMessage.assert_awaited_once()
        client.chat_delete.assert_awaited_once()

    asyncio.run(main())


def test_quick_turn_never_posts():
    async def main():
        client = AsyncMock()
        reporter = ProgressReporter(client, "C1", "1.2", delay=0)
        reporter.start()
        for _ in range(5):
            await asyncio.sleep(0)
        await reporter.finish()

        client.chat_postMessage.assert_not_awaited()
        client.chat_delete.assert_not_awaited()

    asyncio.run(main())


def test_final_answer_step_alone_never_posts():
    async def main():
        client = AsyncMock()
        reporter = ProgressReporter(client, "C1", "1.2", delay=0)
        reporter.start()
        await reporter.step("putting it together", final=True)
        for _ in range(5):
            await asyncio.sleep(0)
        await reporter.finish()

        client.chat_postMessage.assert_not_awaited()

    asyncio.run(main())


def test_disabled_reporter_never_touches_slack():
    async def main():
        client = AsyncMock()
        reporter = ProgressReporter(client, "C1", None, delay=0, enabled=False)
        reporter.start()
        await reporter.step("searching")
        await reporter.finish()
        client.chat_postMessage.assert_not_awaited()
        client.chat_update.assert_not_awaited()
        client.chat_delete.assert_not_awaited()

    asyncio.run(main())


def test_reporter_uses_boi_name_for_the_status_line():
    from unittest.mock import patch

    from bot.runtime import runtime

    async def main():
        client = AsyncMock()
        client.token = "xoxb-test"
        client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "9.1"})
        old = runtime.user_id
        runtime.user_id = "U_BOI"
        try:
            reporter = ProgressReporter(client, "C1", "1.2", delay=0)
            reporter.start()
            with patch(
                "bot.boi_delivery.user_display",
                AsyncMock(
                    return_value={
                        "username": "Chicen Nugget Boi",
                        "icon_url": "icon",
                    }
                ),
            ):
                await reporter.step("searching Slack")
                for _ in range(5):
                    await asyncio.sleep(0)
                await reporter.finish()
        finally:
            runtime.user_id = old
        kwargs = client.chat_postMessage.call_args.kwargs
        assert kwargs["username"] == "Chicen Nugget Boi"
        assert kwargs["icon_url"] == "icon"

    asyncio.run(main())
