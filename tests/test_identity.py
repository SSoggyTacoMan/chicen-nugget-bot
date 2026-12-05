import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.identity import (
    BOI_NAME_KEY,
    DEFAULT_BOI_NAME,
    assistant_name,
    sync_profile_name,
)


def _client(*, display="Chicen Nugget Bot", real="Chicen Nugget Bot"):
    client = AsyncMock()
    client.users_info = AsyncMock(
        return_value={"user": {"profile": {"display_name": display, "real_name": real}}}
    )
    client.users_profile_set = AsyncMock(return_value={"ok": True})
    return client


def test_assistant_name_defaults_and_trims():
    assert assistant_name(SimpleNamespace(boi_name="  Chicen   Nugget Boi  ")) == (
        "Chicen Nugget Boi"
    )
    assert assistant_name(SimpleNamespace(boi_name="")) == DEFAULT_BOI_NAME
    assert assistant_name(object()) == DEFAULT_BOI_NAME


def test_assistant_name_reads_the_runtime_override(tmp_path):
    from bot.db import Database

    db = Database(str(tmp_path / "boi_name.db"))
    db.init()
    try:
        settings = SimpleNamespace(boi_name="Env Boi")
        assert assistant_name(settings, db) == "Env Boi"
        db.kv_set(BOI_NAME_KEY, "Runtime Boi")
        assert assistant_name(settings, db) == "Runtime Boi"
    finally:
        db.close()


def test_sync_repairs_a_name_that_matches_the_bot_app(tmp_path):
    from bot.db import Database

    db = Database(str(tmp_path / "identity.db"))
    db.init()
    client = _client()

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
            db=db,
        )
    )

    assert result.changed is True
    client.users_profile_set.assert_awaited_once_with(
        profile={"display_name": "Chicen Nugget Boi", "real_name": "Chicen Nugget Boi"}
    )
    assert db.kv_get(BOI_NAME_KEY) == "Chicen Nugget Boi"


def test_sync_leaves_a_custom_name_alone():
    client = _client(display="Maaren's helper", real="Maaren's helper")

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
        )
    )

    assert result.skipped is True
    assert result.changed is False
    client.users_profile_set.assert_not_awaited()


def test_sync_force_renames_a_custom_name():
    client = _client(display="Maaren's helper", real="Maaren's helper")

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
            force=True,
        )
    )

    assert result.changed is True
    client.users_profile_set.assert_awaited_once()


def test_sync_keeps_the_visible_name_when_real_name_is_locked():
    client = _client()
    client.users_profile_set = AsyncMock(
        side_effect=[Exception("real_name is managed"), {"ok": True}]
    )

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
        )
    )

    assert result.changed is True
    assert client.users_profile_set.await_count == 2
    assert client.users_profile_set.await_args_list[-1].kwargs == {
        "profile": {"display_name": "Chicen Nugget Boi"}
    }


def test_sync_reports_a_missing_boi_session():
    result = asyncio.run(
        sync_profile_name(
            None,
            "",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
        )
    )

    assert "not configured" in result.error


def test_boi_command_shows_and_renames_the_account():
    from unittest.mock import patch

    from bot.features.commands import cmd_boi
    from bot.runtime import runtime

    client = _client(display="Old name", real="Old name")
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        bot_name="Chicen Nugget Bot",
        boi_name="Chicen Nugget Boi",
    )
    old = (runtime.settings, runtime.user_client, runtime.user_id, runtime.bot_user_id, runtime.db)
    runtime.settings = settings
    runtime.user_client = client
    runtime.user_id = "U_BOI"
    runtime.bot_user_id = "U_BOT"
    runtime.db = None
    command = {"user_id": "U_OWNER", "channel_id": "D1", "text": ""}
    try:
        with patch("bot.features.commands.post_ephemeral", AsyncMock()) as say:
            asyncio.run(cmd_boi(AsyncMock(), command, AsyncMock()))
        assert "Boi identity" in say.await_args.args[3]
        assert "Chicen Nugget Boi" in say.await_args.args[3]

        command["text"] = "name  nugget boi  "
        with patch("bot.features.commands.post_ephemeral", AsyncMock()) as say:
            asyncio.run(cmd_boi(AsyncMock(), command, AsyncMock()))
        client.users_profile_set.assert_awaited_once_with(
            profile={"display_name": "nugget boi", "real_name": "nugget boi"}
        )
        assert "renamed the Boi account" in say.await_args.args[3]
    finally:
        (
            runtime.settings,
            runtime.user_client,
            runtime.user_id,
            runtime.bot_user_id,
            runtime.db,
        ) = old


def test_boi_command_is_owner_only():
    from unittest.mock import patch

    from bot.features.commands import cmd_boi
    from bot.runtime import runtime

    old = (runtime.settings, runtime.user_client, runtime.user_id)
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", bot_name="Chicen Nugget Bot", boi_name="Chicen Nugget Boi"
    )
    runtime.user_client = _client()
    runtime.user_id = "U_BOI"
    try:
        with patch("bot.features.commands.post_ephemeral", AsyncMock()) as say:
            asyncio.run(
                cmd_boi(
                    AsyncMock(),
                    {"user_id": "U_GUEST", "channel_id": "D1", "text": "name x"},
                    AsyncMock(),
                )
            )
        assert "only the owner" in say.await_args.args[3]
        runtime.user_client.users_profile_set.assert_not_awaited()
    finally:
        runtime.settings, runtime.user_client, runtime.user_id = old



def test_sync_does_not_rewrite_an_already_correct_name():
    client = _client(display="Chicen Nugget Boi", real="Chicen Nugget Boi")

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
            force=True,
        )
    )

    assert result.skipped is True
    client.users_profile_set.assert_not_awaited()


def test_sync_force_updates_the_visible_name_even_if_real_name_matches():
    client = _client(display="Old display", real="Chicen Nugget Boi")

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Boi",
            bot_name="Chicen Nugget Bot",
            force=True,
        )
    )

    assert result.changed is True
    client.users_profile_set.assert_awaited_once_with(
        profile={"display_name": "Chicen Nugget Boi", "real_name": "Chicen Nugget Boi"}
    )


def test_assistant_name_never_equals_the_bot_name():
    settings = SimpleNamespace(boi_name="Chicen Nugget Bot", bot_name="Chicen Nugget Bot")
    assert assistant_name(settings) == DEFAULT_BOI_NAME


def test_sync_refuses_a_name_that_matches_the_bot():
    client = _client(display="Chicen Nugget Boi", real="Chicen Nugget Boi")

    result = asyncio.run(
        sync_profile_name(
            client,
            "U_BOI",
            desired="Chicen Nugget Bot",
            bot_name="Chicen Nugget Bot",
            force=True,
        )
    )

    assert "different from the bot app" in result.error
    client.users_profile_set.assert_not_awaited()


def test_assistant_name_treats_sentinels_as_unset():
    assert (
        assistant_name(
            SimpleNamespace(boi_name="none", bot_name="Chicen Nugget Bot")
        )
        == DEFAULT_BOI_NAME
    )
