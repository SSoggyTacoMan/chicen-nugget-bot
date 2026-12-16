import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.boi_delivery import boi_customization, post_as_boi
from bot.runtime import runtime


def test_customization_only_applies_to_the_bot_app_client():
    old = (runtime.client, runtime.user_client, runtime.user_id)
    bot_client = AsyncMock()
    bot_client.token = "xoxb-test"
    user_client = AsyncMock()
    user_client.token = "xoxc-test"
    runtime.client = bot_client
    runtime.user_client = user_client
    runtime.user_id = "U_BOI"
    try:
        async def run():
            with patch(
                "bot.boi_delivery.user_display",
                AsyncMock(return_value={"username": "Chicen Nugget Boi", "icon_url": "x"}),
            ) as display:
                assert await boi_customization(user_client) == {}
                display.assert_not_awaited()
                assert await boi_customization(bot_client) == {
                    "username": "Chicen Nugget Boi",
                    "icon_url": "x",
                }
                display.assert_awaited_once_with(bot_client, "U_BOI")

        asyncio.run(run())
    finally:
        runtime.client, runtime.user_client, runtime.user_id = old


def test_post_as_boi_sends_with_custom_name_and_avatar():
    old = (runtime.client, runtime.user_client, runtime.user_id)
    bot_client = AsyncMock()
    bot_client.token = "xoxb-test"
    bot_client.chat_postMessage = AsyncMock(return_value=SimpleNamespace(data={"ts": "1.1"}))
    runtime.client = bot_client
    runtime.user_client = None
    runtime.user_id = "U_BOI"
    try:
        async def run():
            with patch(
                "bot.boi_delivery.user_display",
                AsyncMock(return_value={"username": "Chicen Nugget Boi", "icon_url": "icon"}),
            ):
                result = await post_as_boi(
                    bot_client, "C1", "hello", thread_ts="1.0"
                )
            assert result == {"ts": "1.1"}
            kwargs = bot_client.chat_postMessage.call_args.kwargs
            assert kwargs["username"] == "Chicen Nugget Boi"
            assert kwargs["icon_url"] == "icon"
            assert kwargs["thread_ts"] == "1.0"

        asyncio.run(run())
    finally:
        runtime.client, runtime.user_client, runtime.user_id = old


def test_post_chunks_uses_boi_name_for_bot_app_replies():
    from bot.features.agent import _post_chunks

    old = (runtime.client, runtime.user_client, runtime.user_id, runtime.settings)
    bot_client = AsyncMock()
    runtime.client = bot_client
    runtime.user_client = None
    runtime.user_id = "U_BOI"
    bot_client.token = "xoxb-test"
    runtime.settings = SimpleNamespace(chat_chunk_max=1, chat_chunk_delay=0)
    try:
        async def run():
            with patch(
                "bot.boi_delivery.user_display",
                AsyncMock(return_value={"username": "Chicen Nugget Boi", "icon_url": "icon"}),
            ), patch(
                "bot.features.agent.post",
                AsyncMock(return_value={"ts": "1.1"}),
            ) as send:
                await _post_chunks(bot_client, "C1", "hello there")
            kwargs = send.call_args.kwargs
            assert kwargs["username"] == "Chicen Nugget Boi"
            assert kwargs["icon_url"] == "icon"

        asyncio.run(run())
    finally:
        runtime.client, runtime.user_client, runtime.user_id, runtime.settings = old


def test_post_chunks_keeps_mentions_instead_of_escaping_them():
    from bot.features.agent import _post_chunks

    old = (runtime.client, runtime.user_client, runtime.user_id, runtime.settings)
    bot_client = AsyncMock()
    bot_client.token = "xoxb-test"
    runtime.client = bot_client
    runtime.user_client = None
    runtime.user_id = "U_BOI"
    runtime.settings = SimpleNamespace(chat_chunk_max=1, chat_chunk_delay=0)
    try:
        async def run():
            with patch("bot.boi_delivery.user_display", AsyncMock(return_value={})), patch(
                "bot.features.agent.post",
                AsyncMock(return_value={"ts": "1.1"}),
            ) as send:
                await _post_chunks(bot_client, "C1", "hey <@U123>, look")
            assert "<@U123>" in send.call_args.args[2]
            assert "&lt;@U123&gt;" not in send.call_args.args[2]

        asyncio.run(run())
    finally:
        runtime.client, runtime.user_client, runtime.user_id, runtime.settings = old


def test_post_message_tool_defaults_to_boi(tmp_path):
    from bot.ai.tools import ToolContext, Toolbox
    from bot.db import Database

    db = Database(str(tmp_path / "tool_boi.db"))
    db.init()
    client = AsyncMock()
    client.token = "xoxb-test"
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        ai_allow_admins=False,
        admin_private_access=False,
        boi_name="Chicen Nugget Boi",
    )
    old = (runtime.user_id, runtime.client, runtime.user_client)
    runtime.user_id = "U_BOI"
    runtime.client = client
    runtime.user_client = None
    try:
        box = Toolbox(settings, db)
        ctx = ToolContext(
            db=db,
            settings=settings,
            client=client,
            user_client=None,
            bot_user_id="U_BOT",
            user_id="U_OWNER",
            channel_id="C1",
            thread_ts=None,
            is_dm=True,
            is_owner=True,
            is_admin=False,
            bot_client=client,
        )

        async def run():
            with patch(
                "bot.ai.tools.boi_customization",
                AsyncMock(
                    return_value={
                        "username": "Chicen Nugget Boi",
                        "icon_url": "icon",
                    }
                ),
            ), patch(
                "bot.ai.tools.post",
                AsyncMock(return_value={"ts": "1.1"}),
            ) as send:
                result = await box._tool_post_message(
                    {"channel": "C1", "text": "hello"}, ctx
                )
            kwargs = send.call_args.kwargs
            assert kwargs["username"] == "Chicen Nugget Boi"
            assert kwargs["icon_url"] == "icon"
            assert "Boi (delivered by the bot app)" in result

        asyncio.run(run())
    finally:
        runtime.user_id, runtime.client, runtime.user_client = old
        db.close()
