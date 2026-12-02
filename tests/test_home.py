import asyncio
from unittest.mock import AsyncMock, MagicMock

from bot.ai.turns import registry
from bot.db import Database
from bot.features import home
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "home.db"))
    db.init()
    return db


def _settings():
    return MagicMock(
        bot_name="nugget",
        ai_enabled=True,
        ai_model="bot-model",
        ai_assistant_model="boi-model",
        ai_code_model="code-model",
        ai_daily_budget_usd=5.0,
        ai_user_daily_budget_usd=1.0,
    )


def test_home_builds_a_bounded_status_tab(tmp_path):
    db = _db(tmp_path)
    db.add_task("U1", "ship the home tab")
    db.add_reminder("U1", "D1", "standup", __import__("datetime").datetime.now(), None)
    db.add_snippet("welcome", "hi")
    db.add_help_channel("C1")
    db.add_faq("q", "a")
    db.upsert_anchor("C1", "read me", updated_by="U1")
    blocks = home.build_home(db, _settings(), "U1")
    assert len(blocks) <= 50
    text = "\n".join(
        str(block.get("text", {}).get("text", ""))
        for block in blocks
        if block.get("type") in {"section", "header"}
    )
    assert "nugget" in text
    assert "runtime" in text
    assert "spend" in text
    assert "quality" in text
    assert "1 help channels" in text
    assert "1 anchors" in text


def test_guest_home_hides_operator_stats(tmp_path):
    from bot.features.home import build_guest_home

    db = _db(tmp_path)
    db.add_task("U1", "ship it")
    settings = MagicMock()
    settings.bot_name = "nugget"
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = False
    settings.private_access.return_value = False
    blocks = build_guest_home(db, settings, "U1")
    text = "\n".join(
        str(block.get("text", {}).get("text", ""))
        for block in blocks
        if block.get("type") == "section"
    )
    assert "1 open tasks" in text
    assert "spend" not in text.lower()
    assert "quality" not in text.lower()
    assert "workspace" not in text.lower()
    assert any(
        element.get("action_id") == "nugget_home_stop"
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
    )


def test_home_publishes_on_open(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _settings()
        try:
            client = AsyncMock()
            asyncio.run(
                home.on_app_home_opened({"user": "U1", "tab": "home"}, client)
            )
            client.views_publish.assert_awaited_once()
            assert client.views_publish.await_args.kwargs["user_id"] == "U1"
            assert client.views_publish.await_args.kwargs["view"]["type"] == "home"

            client.reset_mock()
            asyncio.run(
                home.on_app_home_opened({"user": "U1", "tab": "messages"}, client)
            )
            client.views_publish.assert_not_awaited()
        finally:
            runtime.db, runtime.settings = old


def test_home_command_and_refresh(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _settings()
        try:
            client = AsyncMock()
            await home.cmd_home(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "D1", "text": ""},
                client,
            )
            client.views_publish.assert_awaited_once()
            client.chat_postEphemeral.assert_awaited_once()

            client.reset_mock()
            await home.on_home_refresh(
                AsyncMock(), {"user": {"id": "U1"}}, client
            )
            client.views_publish.assert_awaited_once()
        finally:
            runtime.db, runtime.settings = old


def test_home_stop_cancels_only_the_callers_turns():
    async def main():
        registry.reset()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.Event().wait()

        mine = asyncio.create_task(work())
        theirs = asyncio.create_task(work())
        await started.wait()
        registry.register("dm:U1", mine, user_id="U1", channel_id="D1", thread_ts=None)
        registry.register("dm:U2", theirs, user_id="U2", channel_id="D2", thread_ts=None)
        try:
            client = AsyncMock()
            client.conversations_open.return_value = {"channel": {"id": "D1"}}
            await home.on_home_stop(
                AsyncMock(), {"user": {"id": "U1"}}, client
            )
            await asyncio.sleep(0)
            assert mine.cancelled() is True
            assert theirs.cancelled() is False
            client.chat_postEphemeral.assert_awaited_once()
            client.views_publish.assert_awaited_once()
        finally:
            theirs.cancel()
            try:
                await theirs
            except asyncio.CancelledError:
                pass
            registry.reset()

    asyncio.run(main())


def test_home_hides_operator_stats_from_members(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.side_effect = lambda user: user == "U_ADMIN"
        settings.private_access.side_effect = lambda user: user == "U_OWNER"
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await home.publish_home(client, "U_MEMBER")
            blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
            text = "\n".join(
                str(block.get("text", {}).get("text", ""))
                for block in blocks
                if block.get("type") in {"section", "header", "context"}
            )
            assert "spend" not in text.lower()
            assert "quality" not in text.lower()
            assert "workspace" not in text.lower()
            assert "database" not in text.lower()
            assert "commands" in text

            client.reset_mock()
            await home.publish_home(client, "U_ADMIN")
            blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
            text = "\n".join(
                str(block.get("text", {}).get("text", ""))
                for block in blocks
                if block.get("type") in {"section", "header", "context"}
            )
            assert "spend" in text.lower()
            assert "quality" in text.lower()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())
