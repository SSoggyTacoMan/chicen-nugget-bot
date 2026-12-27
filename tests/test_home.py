import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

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


def _text(blocks):
    """Every user-visible string, including fields and context elements."""
    parts = []
    for block in blocks:
        text = block.get("text")
        if isinstance(text, dict):
            parts.append(str(text.get("text", "")))
        for field in block.get("fields") or []:
            parts.append(str(field.get("text", "")))
        for element in block.get("elements") or []:
            if isinstance(element, dict) and element.get("type") == "mrkdwn":
                parts.append(str(element.get("text", "")))
    return "\n".join(parts)


def _published_text(client):
    return _text(client.views_publish.await_args.kwargs["view"]["blocks"])


def test_home_builds_a_bounded_personal_tab(tmp_path):
    db = _db(tmp_path)
    db.add_task("U1", "ship the home tab")
    db.add_reminder("U1", "D1", "standup", __import__("datetime").datetime.now(), None)
    blocks = home.build_home(db, _settings(), "U1")
    assert len(blocks) <= 50
    text = _text(blocks)
    assert "nugget" in text
    assert "quick add" in text
    assert "admin" in text
    assert "setup" in text
    assert "private to you" in text
    action_ids = {
        element.get("action_id")
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
    }
    assert "nugget_home_status" in action_ids


def test_home_greets_by_name_and_summarizes_the_day(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    db.add_task("U1", "ship it")
    db.add_task("U1", "write docs")
    now = datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo())
    db.add_reminder("U1", "dm:U1", "standup", now + timedelta(hours=1), None)
    blocks = home.build_home(
        db, _settings(), "U1", display_name="Maaren van der Berg", now=now
    )
    text = _text(blocks)
    assert "Good morning, Maaren" in text
    assert "2 open tasks" in text
    assert "next reminder in 1h" in text


def test_guest_home_has_an_empty_state_that_teaches_quick_add(tmp_path):
    db = _db(tmp_path)
    settings = MagicMock(bot_name="nugget")
    blocks = home.build_guest_home(db, settings, "U1")
    text = _text(blocks)
    assert "Nothing queued" in text
    assert "10m stretch" in text
    assert "private to you" in text
    assert "snapshot" not in text
    assert "this week" not in text


def test_home_links_to_the_bot_dm(tmp_path):
    db = _db(tmp_path)
    old = (runtime.bot_user_id, runtime.team_id)
    runtime.bot_user_id, runtime.team_id = "U_BOT", "T1"
    try:
        blocks = home.build_guest_home(db, MagicMock(bot_name="nugget"), "U1")
    finally:
        runtime.bot_user_id, runtime.team_id = old
    urls = [
        element.get("url")
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
        if element.get("url")
    ]
    assert urls == ["https://slack.com/app_redirect?channel=U_BOT&team=T1"]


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
    text = _text(blocks)
    assert "1 open task" in text
    assert "private to you" in text
    assert "spend" not in text.lower()
    assert "quality" not in text.lower()
    assert "workspace" not in text.lower()
    action_ids = {
        element.get("action_id")
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
    }
    assert "nugget_home_stop" in action_ids
    assert "nugget_home_tasks" in action_ids
    assert "nugget_home_behavior" not in action_ids


def test_operator_home_separates_admin_tools(tmp_path):
    db = _db(tmp_path)
    db.kv_set("config:ambient_ai", "false")
    db.kv_set("config:mac_bridge_url", "http://mac.local")
    db.kv_set("config:mac_bridge_token", "secret")
    blocks = home.build_home(db, _settings(), "U1", can_configure=True)

    elements = [
        element
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
    ]
    action_ids = {element.get("action_id") for element in elements}
    assert "nugget_home_setup_more" in action_ids
    assert "nugget_home_status" in action_ids

    text = _text(blocks)
    assert "admin" in text
    assert "2/6 connected" in text
    assert "setup" in text


def test_guest_home_offers_quick_add_reminder_menu_and_mute(tmp_path):
    db = _db(tmp_path)
    db.opt_out("U1")
    reminder_id = db.add_reminder(
        "U1",
        "dm:U1",
        "standup",
        datetime.now() + timedelta(hours=1),
        None,
    )
    settings = MagicMock(bot_name="nugget", owner_user_id="U_OWNER")
    settings.is_admin.return_value = False
    settings.private_access.return_value = False
    blocks = home.build_guest_home(db, settings, "U1")

    input_ids = {block.get("block_id") for block in blocks if block.get("type") == "input"}
    assert input_ids == {home.TASK_INPUT_BLOCK, home.REMIND_INPUT_BLOCK}
    assert all(
        block.get("dispatch_action") is True
        and block["element"].get("dispatch_action_config")
        == {"trigger_actions_on": ["on_enter_pressed"]}
        for block in blocks
        if block.get("type") == "input"
    )

    overflows = [
        block["accessory"]
        for block in blocks
        if block.get("type") == "section"
        and (block.get("accessory") or {}).get("action_id") == "nugget_home_reminder"
    ]
    assert len(overflows) >= 1
    values = set()
    for overflow in overflows:
        values.update(option["value"] for option in overflow["options"])
    assert f"reminder:{reminder_id}:snooze:60" in values
    assert f"reminder:{reminder_id}:cancel" in values

    mute = next(
        element
        for block in blocks
        if block.get("type") == "actions"
        for element in block.get("elements", [])
        if element.get("action_id") == "nugget_home_mute"
    )
    assert mute["initial_options"][0]["value"] == "mute"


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
            client.chat_postEphemeral.assert_not_awaited()
            client.views_publish.assert_awaited_once()
            assert "stopped 1 turn" in _published_text(client)
        finally:
            theirs.cancel()
            try:
                await theirs
            except asyncio.CancelledError:
                pass
            registry.reset()

    asyncio.run(main())


def test_home_behavior_toggles_write_config(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await home.on_home_behavior(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {
                            "action_id": "nugget_home_behavior",
                            "selected_options": [
                                {"value": "recaps"},
                                {"value": "welcomer"},
                            ],
                        }
                    ],
                },
                client,
            )
            assert db.kv_get("config:recaps") == "true"
            assert db.kv_get("config:welcomer") == "true"
            assert db.kv_get("config:ambient_ai") == "false"
            assert db.kv_get("config:thread_followups") == "false"
            client.views_publish.assert_awaited_once()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_behavior_toggles_reject_non_admins(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = False
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await home.on_home_behavior(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {
                            "action_id": "nugget_home_behavior",
                            "selected_options": [{"value": "recaps"}],
                        }
                    ],
                },
                client,
            )
            assert db.kv_get("config:recaps") is None
            client.views_publish.assert_not_awaited()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_more_setup_dms_the_panel(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            client.chat_postMessage.return_value = MagicMock(data={"ok": True})
            await home.on_home_setup_more(
                AsyncMock(), {"user": {"id": "U1"}}, client
            )
            client.chat_postMessage.assert_awaited_once()
            assert client.chat_postMessage.await_args.kwargs["channel"] == "U1"
            blocks = client.chat_postMessage.await_args.kwargs["blocks"]
            assert any(
                element.get("action_id") == "setup_open_google"
                for block in blocks
                if block.get("type") == "actions"
                for element in block.get("elements", [])
            )
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_task_checkboxes_complete_only_the_callers_tasks(tmp_path):
    async def main():
        db = _db(tmp_path)
        mine = db.add_task("U1", "ship the home tab")
        theirs = db.add_task("U2", "someone else's task")
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await home.on_home_tasks(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {
                            "action_id": "nugget_home_tasks",
                            "selected_options": [{"value": f"task:{mine}"}],
                        }
                    ],
                },
                client,
            )
            by_id = {task["id"]: task for task in db.list_tasks("U1", show_all=True)}
            assert by_id[mine]["done"] == 1
            others = {task["id"]: task for task in db.list_tasks("U2", show_all=True)}
            assert others[theirs]["done"] == 0
            client.views_publish.assert_awaited_once()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_add_task_reads_the_input(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            await home.on_home_task_add(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [{"action_id": home.TASK_ADD_ACTION}],
                    "view": {
                        "state": {
                            "values": {
                                home.TASK_INPUT_BLOCK: {
                                    home.TASK_INPUT_ACTION: {
                                        "value": "write the home docs"
                                    }
                                }
                            }
                        }
                    },
                },
                client,
            )
            assert [task["title"] for task in db.list_tasks("U1")] == [
                "write the home docs"
            ]
            client.views_publish.assert_awaited_once()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_remind_add_creates_a_dm_reminder(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        settings.max_reminders = 20
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            client.conversations_open.return_value = {"channel": {"id": "D1"}}
            await home.on_home_remind_add(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [{"action_id": home.REMIND_ADD_ACTION}],
                    "state": {
                        "values": {
                            home.REMIND_INPUT_BLOCK: {
                                home.REMIND_INPUT_ACTION: {
                                    "value": "10m stretch"
                                }
                            }
                        }
                    },
                },
                client,
            )
            rows = db.list_reminders("U1")
            assert len(rows) == 1
            assert rows[0]["text"] == "stretch"
            assert rows[0]["target"] == "dm:U1"
            client.chat_postEphemeral.assert_not_awaited()
            client.views_publish.assert_awaited_once()
            assert f"#{rows[0]['id']}" in _published_text(client)
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_quick_add_enter_submits(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        settings.max_reminders = 20
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            client.conversations_open.return_value = {"channel": {"id": "D1"}}
            await home.on_home_task_add(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {"action_id": home.TASK_INPUT_ACTION, "value": "from enter"}
                    ],
                },
                client,
            )
            assert [task["title"] for task in db.list_tasks("U1")] == ["from enter"]

            await home.on_home_remind_add(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {"action_id": home.REMIND_INPUT_ACTION, "value": "10m stretch"}
                    ],
                },
                client,
            )
            rows = db.list_reminders("U1")
            assert len(rows) == 1
            assert rows[0]["text"] == "stretch"
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_reminder_menu_snoozes_and_cancels_own_reminders(tmp_path):
    async def main():
        db = _db(tmp_path)
        mine = db.add_reminder(
            "U1", "dm:U1", "stretch", datetime.now() + timedelta(hours=1), None
        )
        theirs = db.add_reminder(
            "U2", "dm:U2", "not mine", datetime.now() + timedelta(hours=1), None
        )
        before = db.reminder(mine)["next_run"]
        theirs_before = db.reminder(theirs)["next_run"]
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()

            async def action(value: str) -> None:
                await home.on_home_reminder(
                    AsyncMock(),
                    {
                        "user": {"id": "U1"},
                        "actions": [
                            {
                                "action_id": "nugget_home_reminder",
                                "selected_option": {"value": value},
                            }
                        ],
                    },
                    client,
                )

            await action(f"reminder:{mine}:snooze:60")
            assert db.reminder(mine)["next_run"] > before
            assert db.reminder(mine)["done"] == 0

            await action(f"reminder:{theirs}:cancel")
            assert db.reminder(theirs)["done"] == 0
            assert db.reminder(theirs)["next_run"] == theirs_before

            await action(f"reminder:{mine}:cancel")
            assert db.reminder(mine)["done"] == 1
            assert client.views_publish.await_count == 2
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_mute_toggle_sets_and_clears_optout(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()

            async def toggle(selected: list[dict[str, str]]) -> None:
                await home.on_home_mute(
                    AsyncMock(),
                    {
                        "user": {"id": "U1"},
                        "actions": [
                            {
                                "action_id": "nugget_home_mute",
                                "selected_options": selected,
                            }
                        ],
                    },
                    client,
                )

            await toggle([{"value": "mute"}])
            assert db.is_opted_out("U1") is True
            await toggle([])
            assert db.is_opted_out("U1") is False
            assert client.views_publish.await_count == 2
        finally:
            runtime.db, runtime.settings = old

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
            text = _text(blocks)
            assert "spend" not in text.lower()
            assert "quality" not in text.lower()
            assert "workspace" not in text.lower()
            assert "database" not in text.lower()
            assert "admin" not in text.lower()
            assert "setup" not in text.lower()
            assert "private to you" in text

            client.reset_mock()
            await home.publish_home(client, "U_ADMIN")
            blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
            text = _text(blocks)
            assert "spend" in text.lower()
            assert "admin" in text.lower()
            assert "quality" not in text.lower()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_status_dm_is_operator_only(tmp_path):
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
            with patch.object(home, "post", AsyncMock()) as post, patch.object(
                home, "_message_line", AsyncMock(return_value="")
            ):
                await home.on_home_status(
                    AsyncMock(), {"user": {"id": "U_MEMBER"}}, client
                )
                post.assert_not_awaited()

                await home.on_home_status(
                    AsyncMock(), {"user": {"id": "U_ADMIN"}}, client
                )
                post.assert_awaited_once()
                assert post.await_args.kwargs["blocks"]
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_week_line_shows_the_week_at_a_glance(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    db.add_task("U1", "ship it")
    done = db.add_task("U1", "old task")
    db.complete_task(done, "U1")
    db.add_reminder(
        "U1", "dm:U1", "standup", datetime.now(tzinfo()) + timedelta(hours=1), None
    )
    blocks = home.build_guest_home(
        db, MagicMock(bot_name="nugget"), "U1", now=datetime.now(tzinfo())
    )
    text = _text(blocks)
    assert "this week" in text
    assert "1 done · 2 added" in text
    assert "▓▓▓▓░░░░" in text


def test_home_relative_times_use_the_calendar():
    from bot.utils.tz import tzinfo

    now = datetime(2026, 1, 5, 22, 0, tzinfo=tzinfo())
    assert home._relative_when(now + timedelta(hours=2), now) == "in 2h"
    assert home._relative_when(now + timedelta(hours=6), now) == "tomorrow 04:00"
    assert (
        home._relative_when(datetime(2026, 1, 7, 4, 0, tzinfo=tzinfo()), now)
        == "Wed 04:00"
    )


def test_home_week_line_hides_without_task_activity(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    now = datetime.now(tzinfo())
    db.add_task("U1", "ship it")
    text = _text(
        home.build_guest_home(db, MagicMock(bot_name="nugget"), "U1", now=now)
    )
    assert "this week" in text
    assert "0 done · 1 added" in text
    assert "next reminder" not in text
    assert "none yet" in text

    reminder_db = Database(str(tmp_path / "reminders.db"))
    reminder_db.init()
    reminder_db.add_reminder(
        "U1", "dm:U1", "meds", now + timedelta(hours=2), None
    )
    text = _text(
        home.build_guest_home(
            reminder_db, MagicMock(bot_name="nugget"), "U1", now=now
        )
    )
    assert "meds" in text
    assert "this week" not in text


def test_home_week_line_survives_completed_tasks(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    task_id = db.add_task("U1", "shipped it")
    db.complete_task(task_id, "U1")
    text = _text(
        home.build_guest_home(
            db, MagicMock(bot_name="nugget"), "U1", now=datetime.now(tzinfo())
        )
    )
    assert "this week" in text
    assert "1 done · 1 added" in text


def test_home_reminder_list_caps_at_three_with_a_pointer(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    now = datetime.now(tzinfo())
    for index in range(5):
        db.add_reminder(
            "U1",
            "dm:U1",
            f"reminder {index}",
            now + timedelta(hours=index + 3),
            None,
        )
    text = _text(
        home.build_guest_home(db, MagicMock(bot_name="nugget"), "U1", now=now)
    )
    assert "+2 more · `/nugget reminders`" in text


def test_calendar_is_hidden_when_google_is_unavailable(tmp_path):
    from bot.utils.tz import tzinfo

    async def main():
        home._CALENDAR_CACHE.clear()
        try:
            with patch.object(
                home, "google_access_token", AsyncMock(return_value=None)
            ):
                events = await home._calendar_events(
                    _db(tmp_path), _settings(), datetime.now(tzinfo())
                )
            assert events is None
        finally:
            home._CALENDAR_CACHE.clear()

    asyncio.run(main())


def test_home_summary_flags_quiet_mode(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    db.opt_out("U1")
    blocks = home.build_guest_home(
        db, MagicMock(bot_name="nugget"), "U1", now=datetime.now(tzinfo())
    )
    assert "quiet mode on" in _text(blocks)


def test_setup_blocks_point_at_the_next_missing_connection(tmp_path):
    db = _db(tmp_path)
    settings = _settings()
    settings.owner_user_id = "U_OWNER"
    db.kv_set("config:mac_bridge_url", "http://mac.local")
    db.kv_set("config:mac_bridge_token", "secret")
    blocks = home.build_home(db, settings, "U_OWNER", can_configure=True)
    text = _text(blocks)
    assert "2/6 connected" in text
    assert "next: connect *Google*" in text

    for key, value in {
        "google_client_id": "id",
        "google_client_secret": "secret",
        "google_refresh_token": "refresh",
        "github_username": "octocat",
        "github_token": "token",
        "imap_host": "imap.example.com",
        "imap_user": "me@example.com",
        "imap_password": "password",
    }.items():
        db.kv_set(f"config:{key}", value)
    old_client = runtime.user_client
    runtime.user_client = MagicMock()
    try:
        blocks = home.build_home(db, settings, "U_OWNER", can_configure=True)
    finally:
        runtime.user_client = old_client
    text = _text(blocks)
    assert "everything is connected" in text
    assert "/nugget setup status" in text


def test_home_reminder_modal_opens_with_both_inputs(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _settings()
        try:
            client = AsyncMock()
            await home.on_home_reminder_new(
                AsyncMock(),
                {"user": {"id": "U1"}, "trigger_id": "T1"},
                client,
            )
            client.views_open.assert_awaited_once()
            view = client.views_open.await_args.kwargs["view"]
            assert view["callback_id"] == home.REMINDER_MODAL_CALLBACK
            assert [
                block.get("block_id")
                for block in view["blocks"]
                if block.get("type") == "input"
            ] == [home.REMINDER_MODAL_TEXT, home.REMINDER_MODAL_WHEN]
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_reminder_modal_creates_a_reminder(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.max_reminders = 20
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            client.conversations_open.return_value = {"channel": {"id": "D1"}}
            ack = AsyncMock()
            await home.on_home_reminder_submit(
                ack,
                {"user": {"id": "U1"}},
                {
                    "state": {
                        "values": {
                            home.REMINDER_MODAL_TEXT: {
                                "text": {"value": "stretch"}
                            },
                            home.REMINDER_MODAL_WHEN: {
                                "when": {"value": "10m"}
                            },
                        }
                    }
                },
                client,
            )
            rows = db.list_reminders("U1")
            assert len(rows) == 1
            assert rows[0]["text"] == "stretch"
            ack.assert_awaited_once_with()
            client.chat_postEphemeral.assert_not_awaited()
            client.views_publish.assert_awaited_once()
            assert f"#{rows[0]['id']}" in _published_text(client)
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_reminder_modal_rejects_an_unreadable_time(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _settings()
        try:
            client = AsyncMock()
            ack = AsyncMock()
            await home.on_home_reminder_submit(
                ack,
                {"user": {"id": "U1"}},
                {
                    "state": {
                        "values": {
                            home.REMINDER_MODAL_TEXT: {
                                "text": {"value": "stretch"}
                            },
                            home.REMINDER_MODAL_WHEN: {
                                "when": {"value": "whenever"}
                            },
                        }
                    }
                },
                client,
            )
            assert db.list_reminders("U1") == []
            ack.assert_awaited_once()
            assert ack.await_args.kwargs["response_action"] == "errors"
            assert home.REMINDER_MODAL_WHEN in ack.await_args.kwargs["errors"]
            client.views_publish.assert_not_awaited()
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_attention_card_flags_overdue_reminders(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    now = datetime.now(tzinfo())
    db.add_reminder("U1", "dm:U1", "standup", now - timedelta(hours=2), None)
    blocks = home.build_guest_home(
        db, MagicMock(bot_name="nugget"), "U1", now=now
    )
    text = _text(blocks)
    assert "overdue" in text
    assert "2h late" in text
    assert "standup" in text
    cards = [
        block
        for block in blocks
        if block.get("type") == "section"
        and (block.get("accessory") or {}).get("action_id")
        == "nugget_home_reminder"
    ]
    assert len(cards) == 2


def test_home_calendar_block_renders_and_escapes_events(tmp_path):
    from bot.utils.tz import tzinfo

    db = _db(tmp_path)
    events = [
        {
            "time": "09:00–09:15",
            "title": "standup",
            "location": "Room 2",
        },
        {"time": "all day", "title": "focus <day>", "location": ""},
    ]
    blocks = home.build_home(
        db,
        _settings(),
        "U1",
        now=datetime.now(tzinfo()),
        calendar_events=events,
    )
    text = _text(blocks)
    assert "calendar · today" in text
    assert "09:00–09:15" in text
    assert "standup" in text
    assert "Room 2" in text
    assert "focus &lt;day&gt;" in text


def test_home_calendar_is_absent_when_not_provided(tmp_path):
    db = _db(tmp_path)
    blocks = home.build_home(db, _settings(), "U1")
    assert "calendar · today" not in _text(blocks)


def test_home_calendar_says_when_today_is_clear(tmp_path):
    db = _db(tmp_path)
    blocks = home.build_home(db, _settings(), "U1", calendar_events=[])
    assert "nothing scheduled today" in _text(blocks)


def test_home_publishes_calendar_only_for_private_operators(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.side_effect = lambda user: user in {
            "U_OWNER",
            "U_ADMIN",
        }
        settings.private_access.side_effect = lambda user: user == "U_OWNER"
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()
            events = [
                {"time": "09:00", "title": "standup", "location": ""}
            ]
            with patch.object(
                home,
                "_calendar_events",
                AsyncMock(return_value=events),
            ) as calendar:
                await home.publish_home(client, "U_OWNER")
                calendar.assert_awaited_once()
                blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
                assert "calendar · today" in _text(blocks)

                client.reset_mock()
                calendar.reset_mock()
                await home.publish_home(client, "U_ADMIN")
                calendar.assert_not_awaited()
                blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
                assert "calendar · today" not in _text(blocks)
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_calendar_events_parse_and_cache_today(tmp_path):
    from zoneinfo import ZoneInfo

    async def main():
        db = _db(tmp_path)
        now = datetime(2026, 1, 5, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
        calls: list[str] = []

        class Response:
            status_code = 200

            def json(self):
                return {
                    "items": [
                        {
                            "summary": "standup",
                            "start": {"dateTime": "2026-01-05T09:00:00+01:00"},
                            "end": {"dateTime": "2026-01-05T09:15:00+01:00"},
                            "location": "Room 2",
                        },
                        {
                            "summary": "holiday",
                            "start": {"date": "2026-01-05"},
                            "end": {"date": "2026-01-06"},
                        },
                    ]
                }

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params=None):
                calls.append(url)
                return Response()

        home._CALENDAR_CACHE.clear()
        try:
            with patch.object(
                home,
                "google_access_token",
                AsyncMock(return_value="token"),
            ), patch.object(home.httpx, "AsyncClient", Client):
                events = await home._calendar_events(db, _settings(), now)
                again = await home._calendar_events(db, _settings(), now)
            assert len(calls) == 1
            assert events == again
            assert events[0]["time"] == "09:00–09:15"
            assert events[0]["title"] == "standup"
            assert events[0]["location"] == "Room 2"
            assert events[1]["time"] == "all day"
        finally:
            home._CALENDAR_CACHE.clear()

    asyncio.run(main())


def _owner_settings():
    settings = _settings()
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.return_value = True
    settings.max_reminders = 20
    settings.weather_default_location = None
    return settings


def _input_ids(client):
    blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
    return {block["block_id"] for block in blocks if block.get("type") == "input"}


def test_home_quick_add_clears_inputs_only_after_success(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _owner_settings()
        home._INPUT_NONCE.pop("U_CLEAR", None)
        try:
            client = AsyncMock()
            await home.on_home_refresh(AsyncMock(), {"user": {"id": "U_CLEAR"}}, client)
            before = _input_ids(client)

            # An unreadable time keeps the typed text (same block ids) and says why.
            await home.on_home_remind_add(
                AsyncMock(),
                {
                    "user": {"id": "U_CLEAR"},
                    "actions": [
                        {"action_id": home.REMIND_INPUT_ACTION, "value": "whenever stretch"}
                    ],
                },
                client,
            )
            assert _input_ids(client) == before
            assert "couldn't read the time" in _published_text(client)
            assert db.list_reminders("U_CLEAR") == []

            # A task added from the rotated block is read and then cleared.
            rotated = {
                block_id: {home.TASK_INPUT_ACTION: {"value": "water plants"}}
                for block_id in before
                if block_id.startswith(home.TASK_INPUT_BLOCK)
            }
            await home.on_home_task_add(
                AsyncMock(),
                {
                    "user": {"id": "U_CLEAR"},
                    "actions": [{"action_id": home.TASK_ADD_ACTION}],
                    "view": {"state": {"values": rotated}},
                },
                client,
            )
            assert [t["title"] for t in db.list_tasks("U_CLEAR")] == ["water plants"]
            after = _input_ids(client)
            assert after.isdisjoint(before)
            assert all(
                block_id.split(".")[0] in {home.TASK_INPUT_BLOCK, home.REMIND_INPUT_BLOCK}
                for block_id in after
            )
            assert "added · water plants" in _published_text(client)

            # The next add reads from the new ids too.
            fresh = {
                block_id: {home.TASK_INPUT_ACTION: {"value": "call mum"}}
                for block_id in after
                if block_id.startswith(home.TASK_INPUT_BLOCK)
            }
            await home.on_home_task_add(
                AsyncMock(),
                {
                    "user": {"id": "U_CLEAR"},
                    "actions": [{"action_id": home.TASK_ADD_ACTION}],
                    "view": {"state": {"values": fresh}},
                },
                client,
            )
            assert len(db.list_tasks("U_CLEAR")) == 2
        finally:
            runtime.db, runtime.settings = old
            home._INPUT_NONCE.pop("U_CLEAR", None)

    asyncio.run(main())


def test_home_finishing_a_task_offers_undo(tmp_path):
    async def main():
        db = _db(tmp_path)
        task_id = db.add_task("U1", "file taxes")
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _owner_settings()
        try:
            client = AsyncMock()
            await home.on_home_tasks(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [
                        {
                            "action_id": "nugget_home_tasks",
                            "selected_options": [
                                {
                                    "value": f"task:{task_id}",
                                    "text": {"type": "plain_text", "text": "file taxes"},
                                }
                            ],
                        }
                    ],
                },
                client,
            )
            assert db.list_tasks("U1") == []
            blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
            undo = [
                block["accessory"]
                for block in blocks
                if (block.get("accessory") or {}).get("action_id") == home.TASK_UNDO_ACTION
            ]
            assert undo and undo[0]["value"] == str(task_id)
            assert "done · file taxes" in _text(blocks)

            # Someone else's undo does nothing.
            await home.on_home_task_undo(
                AsyncMock(),
                {
                    "user": {"id": "U2"},
                    "actions": [{"action_id": home.TASK_UNDO_ACTION, "value": str(task_id)}],
                },
                client,
            )
            assert db.list_tasks("U1") == []

            await home.on_home_task_undo(
                AsyncMock(),
                {
                    "user": {"id": "U1"},
                    "actions": [{"action_id": home.TASK_UNDO_ACTION, "value": str(task_id)}],
                },
                client,
            )
            assert [t["title"] for t in db.list_tasks("U1")] == ["file taxes"]
            assert "back on your list" in _published_text(client)
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_snooze_and_cancel_say_what_happened(tmp_path):
    async def main():
        db = _db(tmp_path)
        rid = db.add_reminder(
            "U1", "dm:U1", "stretch", datetime.now() + timedelta(minutes=5), None
        )
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, _owner_settings()
        try:
            client = AsyncMock()

            def pick(value):
                return {
                    "user": {"id": "U1"},
                    "actions": [
                        {
                            "action_id": "nugget_home_reminder",
                            "selected_option": {"value": value},
                        }
                    ],
                }

            await home.on_home_reminder(AsyncMock(), pick(f"reminder:{rid}:snooze:60"), client)
            assert f"snoozed #{rid}" in _published_text(client)
            await home.on_home_reminder(AsyncMock(), pick(f"reminder:{rid}:cancel"), client)
            assert f"cancelled reminder #{rid}" in _published_text(client)
            assert db.list_reminders("U1") == []
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_home_open_task_count_is_not_capped_at_thirty(tmp_path):
    db = _db(tmp_path)
    for index in range(35):
        db.add_task("U1", f"task {index}")
    text = _text(home.build_guest_home(db, MagicMock(bot_name="nugget"), "U1"))
    assert "35 open tasks" in text
    assert "open tasks · 35" in text


def test_home_weather_errors_use_the_short_ttl(monkeypatch):
    async def main():
        home._WEATHER_CACHE.clear()
        calls = 0

        async def boom(location):
            nonlocal calls
            calls += 1
            raise RuntimeError("down")

        monkeypatch.setattr(home.weather, "current", boom)
        settings = MagicMock(weather_default_location="Oslo")
        clock = [1000.0]
        monkeypatch.setattr(home.time, "monotonic", lambda: clock[0])
        assert await home._weather_line(settings) is None
        clock[0] += home._WEATHER_ERROR_TTL - 1
        assert await home._weather_line(settings) is None
        assert calls == 1
        clock[0] += 2
        assert await home._weather_line(settings) is None
        assert calls == 2
        home._WEATHER_CACHE.clear()

    asyncio.run(main())


def _home_elements(blocks):
    found = []
    for block in blocks:
        found.extend(block.get("elements", []))
        if block.get("accessory"):
            found.append(block["accessory"])
    return found


def test_home_behavior_card_is_admin_only(tmp_path):
    db = _db(tmp_path)
    ids = {e.get("action_id") for e in _home_elements(home.build_home(db, _settings(), "U1"))}
    assert not ids & {"nugget_home_behavior", "nugget_home_gag", "nugget_home_identity"}

    blocks = home.build_home(db, _settings(), "U1", can_configure=True)
    assert len(blocks) <= 50
    elements = {e.get("action_id"): e for e in _home_elements(blocks)}
    assert {"nugget_home_behavior", "nugget_home_gag", "nugget_home_identity"} <= set(elements)
    assert "nugget_home_stop" in elements  # footer controls survive the 50-block cap
    assert elements["nugget_home_gag"]["initial_option"]["value"] == "follow"
    assert elements["nugget_home_identity"]["initial_option"]["value"] == "bot"

    db.kv_set("config:unsubscribe_gag", "off")
    db.kv_set("config:nonai_identity", "boi")
    db.kv_set("config:ambient_ai", "false")
    elements = {
        e.get("action_id"): e
        for e in _home_elements(home.build_home(db, _settings(), "U1", can_configure=True))
    }
    assert elements["nugget_home_gag"]["initial_option"]["value"] == "off"
    assert elements["nugget_home_identity"]["initial_option"]["value"] == "boi"
    checked = {o["value"] for o in elements["nugget_home_behavior"]["initial_options"]}
    assert "ambient_ai" not in checked and "recaps" in checked


def test_home_gag_and_identity_selects_write_config(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.return_value = True
        runtime.db, runtime.settings = db, settings
        try:
            client = AsyncMock()

            def body(user, action_id, value):
                return {
                    "user": {"id": user},
                    "actions": [{"action_id": action_id, "selected_option": {"value": value}}],
                }

            await home.on_home_gag(AsyncMock(), body("U1", "nugget_home_gag", "on"), client)
            await home.on_home_identity(AsyncMock(), body("U1", "nugget_home_identity", "boi"), client)
            assert db.kv_get("config:unsubscribe_gag") == "on"
            assert db.kv_get("config:nonai_identity") == "boi"
            assert client.views_publish.await_count == 2

            # Junk values and wrong action ids are ignored.
            await home.on_home_gag(AsyncMock(), body("U1", "nugget_home_gag", "banana"), client)
            await home.on_home_identity(AsyncMock(), body("U1", "nugget_home_gag", "bot"), client)
            assert db.kv_get("config:unsubscribe_gag") == "on"
            assert db.kv_get("config:nonai_identity") == "boi"

            # Non-admins can't change them.
            settings.is_admin.return_value = False
            await home.on_home_gag(AsyncMock(), body("U2", "nugget_home_gag", "off"), client)
            assert db.kv_get("config:unsubscribe_gag") == "on"
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())


def test_greeting_escapes_display_name():
    from datetime import datetime, UTC

    from bot.features import home

    blocks = home._greeting_blocks(
        None, "U1", display_name="<!here><@U999>", now=datetime.now(UTC)
    )
    text = blocks[0]["text"]["text"]
    assert "<!here>" not in text and "<@U999>" not in text
    assert "&lt;!here&gt;" in text and "&lt;@U999&gt;" in text


def test_connection_states_escapes_config_values(monkeypatch):
    from types import SimpleNamespace

    from bot.features import home
    from bot.runtime import runtime

    monkeypatch.setattr(
        runtime,
        "settings",
        SimpleNamespace(owner_user_id="U_OWNER", ai_enabled=True),
    )
    monkeypatch.setattr(runtime, "user_client", object())
    db = MagicMock()
    db.kv_get.return_value = None
    monkeypatch.setattr(runtime, "db", db)

    import bot.integrations as integrations

    monkeypatch.setattr(
        integrations,
        "github_config",
        lambda db, settings: {"username": "evil<!channel>", "token": "t", "repo": ""},
    )
    monkeypatch.setattr(
        home.integrations,
        "github_config",
        lambda db, settings: {"username": "evil<!channel>", "token": "t", "repo": ""},
    )
    monkeypatch.setattr(
        home,
        "assistant_name",
        lambda settings, db: "boi <@U999>",
    )
    blocks = home._connection_states(db, SimpleNamespace())
    import json

    text = json.dumps(blocks)
    assert "<!channel>" not in text and "<@U999>" not in text
    assert "&lt;!channel&gt;" in text and "&lt;@U999&gt;" in text


def test_owner_weather_location_is_not_shown_to_members(tmp_path, monkeypatch):
    async def main():
        db = _db(tmp_path)
        db.kv_set("config:weather_location", "Ownerville")
        old = (runtime.db, runtime.settings)
        settings = _settings()
        settings.owner_user_id = "U_OWNER"
        settings.is_admin.side_effect = lambda user: False
        settings.private_access.side_effect = lambda user: user == "U_OWNER"
        runtime.db, runtime.settings = db, settings
        asked = []

        async def fake_weather(_settings_arg):
            asked.append(True)
            return "Ownerville: 3C"

        monkeypatch.setattr(home, "_weather_line", fake_weather)
        try:
            client = AsyncMock()
            await home.publish_home(client, "U_MEMBER")
            blocks = client.views_publish.await_args.kwargs["view"]["blocks"]
            assert not asked
            assert "Ownerville" not in _text(blocks)

            await home.publish_home(client, "U_OWNER")
            assert asked
        finally:
            runtime.db, runtime.settings = old

    asyncio.run(main())
