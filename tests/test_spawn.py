from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot import slack_api
from bot.ai.tools import ToolContext, Toolbox
from bot.features import approvals, spawn
from bot.runtime import runtime


def _db(tmp_path):
    from bot.db import Database

    db = Database(str(tmp_path / "spawn.db"))
    db.init()
    return db


def _ctx(db, **overrides):
    client = AsyncMock()
    client.token = "xoxb-test"
    values = dict(
        db=db,
        settings=SimpleNamespace(
            owner_user_id="U_OWNER",
            usergroup_id=None,
            ai_allow_admins=False,
            admin_private_access=False,
            boi_name="Chicen Nugget Boi",
        ),
        client=client,
        user_client=None,
        bot_client=client,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="C_HERE",
        thread_ts=None,
        is_dm=False,
        is_owner=True,
        is_admin=False,
        approval_token="test",
    )
    values.update(overrides)
    return ToolContext(**values)


GROUPS = [
    {"id": "S111", "handle": "slack-ping-group", "name": "Slack Ping Group"},
    {"id": "S222", "handle": "events", "name": "Events"},
]


def test_resolve_ping_group_by_handle_name_id_and_mention():
    async def run():
        client = AsyncMock()
        client.usergroups_list.return_value = {"usergroups": GROUPS}
        for query in (
            "@slack-ping-group",
            "slack-ping-group",
            "Slack Ping Group",
            "S111",
            "<!subteam^S111|@slack-ping-group>",
        ):
            group, error = await spawn.resolve_ping_group(client, query)
            assert error == "", (query, error)
            assert group and group["id"] == "S111"
        group, error = await spawn.resolve_ping_group(client, "nope")
        assert group is None and "could not find" in error
        group, error = await spawn.resolve_ping_group(client, "")
        assert group is None and "which ping group" in error

    asyncio.run(run())


def test_resolve_ping_group_reports_missing_scope():
    async def run():
        client = AsyncMock()
        client.usergroups_list.side_effect = RuntimeError("missing_scope")
        group, error = await spawn.resolve_ping_group(client, "@events")
        assert group is None
        assert "usergroups:read" in error

    asyncio.run(run())


def test_spawn_group_button_posts_root_message_and_buttons(tmp_path):
    db = _db(tmp_path)
    group_client = AsyncMock()
    group_client.usergroups_list.return_value = {"usergroups": GROUPS}
    ctx = _ctx(db, user_client=group_client, thread_ts="9.9")
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "1.2"})
            ) as send:
                result = await box.execute(
                    "spawn_group_button",
                    {"group": "@slack-ping-group", "text": "want pings?"},
                    ctx,
                )
            assert "spawned a join button" in result
            assert "ts 1.2" in result
            kwargs = send.call_args.kwargs
            # asked in a thread, but default target is the channel root
            assert kwargs["thread_ts"] is None
            assert send.call_args.args[1] == "C_HERE"
            blocks = kwargs["blocks"]
            assert blocks[0]["text"]["text"] == "want pings?"
            elements = blocks[1]["elements"]
            assert len(elements) == 1
            assert elements[0]["action_id"] == spawn.GROUP_JOIN_ACTION
            assert elements[0]["value"] == "S111"

        asyncio.run(run())
    finally:
        db.close()


def test_spawn_group_button_panel_mode_and_thread(tmp_path):
    db = _db(tmp_path)
    group_client = AsyncMock()
    group_client.usergroups_list.return_value = {"usergroups": GROUPS}
    ctx = _ctx(db, user_client=group_client, thread_ts="9.9")
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "1.2"})
            ) as send:
                result = await box.execute(
                    "spawn_group_button",
                    {"group": "events", "mode": "panel", "thread": True},
                    ctx,
                )
            assert "spawned a panel button for @events" in result
            kwargs = send.call_args.kwargs
            assert kwargs["thread_ts"] == "9.9"
            elements = kwargs["blocks"][1]["elements"]
            assert [item["action_id"] for item in elements] == [
                spawn.GROUP_JOIN_ACTION,
                spawn.GROUP_LEAVE_ACTION,
            ]
            assert all(item["value"] == "S222" for item in elements)

        asyncio.run(run())
    finally:
        db.close()


def test_spawn_group_button_needs_user_token(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db, user_client=None, client=AsyncMock())
    ctx.bot_client = ctx.client
    box = Toolbox(ctx.settings, db)
    old = runtime.user_client
    runtime.user_client = None
    try:
        result = asyncio.run(
            box.execute("spawn_group_button", {"group": "events"}, ctx)
        )
        assert "user token" in result
    finally:
        runtime.user_client = old
        db.close()


def test_group_button_click_adds_and_removes_privately():
    old = runtime.user_client
    runtime.user_client = AsyncMock()
    try:
        respond = AsyncMock()
        with patch(
            "bot.features.spawn.ensure_usergroup_member",
            AsyncMock(return_value="added"),
        ) as add, patch(
            "bot.features.spawn.ensure_usergroup_not_member",
            AsyncMock(return_value="removed"),
        ) as remove:
            ack = AsyncMock()
            asyncio.run(
                spawn.on_group_join(
                    ack,
                    {"user": {"id": "U1"}, "channel": {"id": "C1"}},
                    {"value": "S111"},
                    AsyncMock(),
                    respond,
                )
            )
            assert "you're in the ping group" in respond.call_args.kwargs["text"]
            assert respond.call_args.kwargs["replace_original"] is False
            add.assert_awaited_once_with(runtime.user_client, "S111", "U1")

            asyncio.run(
                spawn.on_group_leave(
                    ack,
                    {"user": {"id": "U1"}, "channel": {"id": "C1"}},
                    {"value": "S111"},
                    AsyncMock(),
                    respond,
                )
            )
            assert "removed you from the ping group" in respond.call_args.kwargs["text"]
            remove.assert_awaited_once_with(runtime.user_client, "S111", "U1")
    finally:
        runtime.user_client = old


def test_spawn_role_picker_posts_toggle_buttons_and_handler(tmp_path):
    db = _db(tmp_path)
    group_client = AsyncMock()
    group_client.usergroups_list.return_value = {"usergroups": GROUPS}
    ctx = _ctx(db, user_client=group_client)
    box = Toolbox(ctx.settings, db)
    old_db, old_user = runtime.db, runtime.user_client
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "1.4"})
            ) as send:
                result = await box.execute(
                    "spawn_role_picker",
                    {
                        "groups": ["@slack-ping-group", "events", "@slack-ping-group"],
                        "text": "pick roles",
                    },
                    ctx,
                )
            assert "spawned a role picker for @slack-ping-group, @events" in result
            blocks = send.call_args.kwargs["blocks"]
            elements = blocks[1]["elements"]
            assert [item["value"] for item in elements] == ["S111", "S222"]
            assert all(
                item["action_id"].startswith(f"{spawn.ROLE_TOGGLE_ACTION}_")
                for item in elements
            )
            assert len({item["action_id"] for item in elements}) == 2

            runtime.user_client = AsyncMock()
            respond = AsyncMock()
            body = {"user": {"id": "U1"}, "channel": {"id": "C1"}}
            with patch(
                "bot.features.spawn.toggle_usergroup_member",
                AsyncMock(side_effect=["added", "removed", "failed_empty"]),
            ) as toggle:
                for expected in (
                    "you're in the ping group",
                    "removed you from the ping group",
                    "won't let me remove the last member",
                ):
                    await spawn.on_role_toggle(
                        AsyncMock(), body, {"value": "S111"}, AsyncMock(), respond
                    )
                    assert expected in respond.call_args.kwargs["text"]
                assert toggle.await_count == 3
                db.add_ban("U_BANNED")
                await spawn.on_role_toggle(
                    AsyncMock(),
                    {"user": {"id": "U_BANNED"}, "channel": {"id": "C1"}},
                    {"value": "S111"},
                    AsyncMock(),
                    respond,
                )
                assert toggle.await_count == 3

        asyncio.run(run())
    finally:
        runtime.db, runtime.user_client = old_db, old_user
        db.close()
    assert (
        approvals.approval_reason("spawn_role_picker", {"groups": ["events"]})
        == "spawn a role-picker button message"
    )


def test_spawn_group_button_is_approval_gated():
    assert (
        approvals.approval_reason("spawn_group_button", {"group": "events"})
        == "spawn a ping-group button message"
    )


def test_spawn_poll_posts_vote_buttons_and_binds_message(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db, thread_ts="9.9")
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "5.5"})
            ) as send:
                result = await box.execute(
                    "spawn_poll",
                    {
                        "question": "pizza or <@U1>?",
                        "options": ["pizza", "tacos"],
                    },
                    ctx,
                )
            assert "spawned poll" in result
            assert "5.5" in result
            kwargs = send.call_args.kwargs
            assert kwargs["thread_ts"] is None
            blocks = kwargs["blocks"]
            assert "&lt;@U1&gt;" in blocks[0]["text"]["text"]
            assert "pizza" in blocks[1]["text"]["text"]
            buttons = blocks[2]["elements"]
            assert [item["action_id"] for item in buttons] == [
                "poll_vote_0",
                "poll_vote_1",
            ]
            assert buttons[0]["value"].endswith(":0")
            poll_id = buttons[0]["value"].split(":", 1)[0]
            row = db.poll(poll_id)
            assert row["channel_id"] == "C_HERE"
            assert row["message_ts"] == "5.5"
            assert row["options"] == ["pizza", "tacos"]

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_poll_validates_options(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        out = asyncio.run(
            box.execute("spawn_poll", {"question": "q", "options": ["only"]}, ctx)
        )
        assert "at least 2 options" in out
        out = asyncio.run(
            box.execute(
                "spawn_poll",
                {"question": "q", "options": [str(i) for i in range(11)]},
                ctx,
            )
        )
        assert "at most 10 options" in out
    finally:
        db.close()
    assert (
        approvals.approval_reason("spawn_poll", {"question": "q"})
        == "spawn a poll message"
    )


def test_manage_usergroups_list_create_update_and_delete(tmp_path):
    db = _db(tmp_path)
    group_client = AsyncMock()
    group_client.usergroups_list.return_value = {"usergroups": GROUPS}
    group_client.usergroups_create.return_value = {
        "usergroup": {"id": "S333", "handle": "builders", "name": "Builders"}
    }
    group_client.usergroups_users_list.return_value = {"users": ["U1"]}
    group_client.usergroups_update.return_value = {"ok": True}
    group_client.usergroups_disable.return_value = {"ok": True}
    ctx = _ctx(db, user_client=group_client)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            listed = await box.execute("manage_usergroups", {"action": "list"}, ctx)
            assert "slack-ping-group" in listed and "S111" in listed

            created = await box.execute(
                "manage_usergroups",
                {"action": "create", "name": "Builders", "handle": "@builders"},
                ctx,
            )
            assert "created ping group @builders" in created
            group_client.usergroups_create.assert_awaited_once_with(
                name="Builders", handle="builders"
            )

            updated = await box.execute(
                "manage_usergroups",
                {"action": "update", "group": "@events", "name": "Events Crew"},
                ctx,
            )
            assert "updated ping group @events" in updated
            group_client.usergroups_update.assert_awaited_once_with(
                usergroup="S222", name="Events Crew"
            )

            members = await box.execute(
                "manage_usergroups", {"action": "members", "group": "events"}, ctx
            )
            assert "U1" in members

            group_client.usergroups_list.side_effect = lambda **kw: {
                "usergroups": GROUPS
                + (
                    [{"id": "S999", "handle": "old-group", "name": "Old Group"}]
                    if kw.get("include_disabled")
                    else []
                )
            }
            group_client.usergroups_enable.return_value = {"ok": True}
            enabled = await box.execute(
                "manage_usergroups",
                {"action": "enable", "group": "@old-group"},
                ctx,
            )
            assert "enabled ping group @old-group" in enabled
            group_client.usergroups_enable.assert_awaited_once_with(usergroup="S999")
            group_client.usergroups_list.side_effect = None
            group_client.usergroups_list.return_value = {"usergroups": GROUPS}

            deleted = await box.execute(
                "manage_usergroups", {"action": "delete", "group": "events"}, ctx
            )
            assert "deleted ping group @events" in deleted
            group_client.usergroups_disable.assert_awaited_once_with(usergroup="S222")

        asyncio.run(run())
    finally:
        db.close()


def test_manage_usergroups_add_and_remove_member(tmp_path):
    db = _db(tmp_path)
    group_client = AsyncMock()
    group_client.usergroups_list.return_value = {"usergroups": GROUPS}
    ctx = _ctx(db, user_client=group_client)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            target_id = "U012345678"
            with patch(
                "bot.ai.tools.user_info",
                AsyncMock(return_value={"id": target_id, "name": "alice"}),
            ), patch(
                "bot.ai.tools.ensure_usergroup_member",
                AsyncMock(return_value="added"),
            ) as add, patch(
                "bot.ai.tools.ensure_usergroup_not_member",
                AsyncMock(return_value="removed"),
            ) as remove:
                added = await box.execute(
                    "manage_usergroups",
                    {"action": "add_member", "group": "events", "user": target_id},
                    ctx,
                )
                assert f"added <@{target_id}> to @events" in added
                add.assert_awaited_once_with(group_client, "S222", target_id)
                removed = await box.execute(
                    "manage_usergroups",
                    {"action": "remove_member", "group": "events", "user": target_id},
                    ctx,
                )
                assert f"removed <@{target_id}> from @events" in removed
                remove.assert_awaited_once_with(group_client, "S222", target_id)

        asyncio.run(run())
    finally:
        db.close()


def test_manage_usergroups_approval_gate():
    assert (
        approvals.approval_reason(
            "manage_usergroups", {"action": "delete", "group": "events"}
        )
        == "manage Slack ping groups (delete)"
    )
    assert (
        approvals.approval_reason("manage_usergroups", {"action": "list"}) is None
    )


def test_spawn_raffle_enter_leave_and_draw(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", is_admin=lambda user: user == "U_ADMIN"
    )
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "18.1"})
            ) as send:
                result = await box.execute(
                    "spawn_raffle",
                    {"title": "Sticker giveaway", "description": "one winner"},
                    ctx,
                )
            assert "spawned raffle" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "0 entries" in blocks[1]["text"]["text"]
            enter_el, draw_el = blocks[2]["elements"]
            assert enter_el["action_id"] == spawn.RAFFLE_ENTER_ACTION
            assert draw_el["action_id"] == spawn.RAFFLE_DRAW_ACTION
            raffle_id = enter_el["value"]

            respond = AsyncMock()
            body1 = {"user": {"id": "U1"}, "channel": {"id": "C_HERE"}}
            body2 = {"user": {"id": "U2"}, "channel": {"id": "C_HERE"}}
            with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
                await spawn.on_raffle_enter(
                    AsyncMock(), body1, {"value": raffle_id}, AsyncMock(), respond
                )
                assert "you entered *Sticker giveaway*" in respond.call_args.kwargs["text"]
                await spawn.on_raffle_enter(
                    AsyncMock(), body2, {"value": raffle_id}, AsyncMock(), respond
                )
                roster = edit.call_args.kwargs["blocks"][1]["text"]["text"]
                assert "<@U1>" in roster and "<@U2>" in roster
                # someone toggles off
                await spawn.on_raffle_enter(
                    AsyncMock(), body2, {"value": raffle_id}, AsyncMock(), respond
                )
                assert "you left *Sticker giveaway*" in respond.call_args.kwargs["text"]
                assert db.raffle_entries(raffle_id) == ["U1"]
                # non-creator can't draw
                await spawn.on_raffle_draw(
                    AsyncMock(), body2, {"value": raffle_id}, AsyncMock(), respond
                )
                assert "only the raffle creator or an admin" in respond.call_args.kwargs["text"]
                assert db.raffle(raffle_id)["winner"] is None
                # creator (owner) draws U1
                await spawn.on_raffle_draw(
                    AsyncMock(),
                    {"user": {"id": "U_OWNER"}, "channel": {"id": "C_HERE"}},
                    {"value": raffle_id},
                    AsyncMock(),
                    respond,
                )
                assert "picked <@U1> as the winner" in respond.call_args.kwargs["text"]
                assert db.raffle(raffle_id)["winner"] == "U1"
                updated_blocks = edit.call_args.kwargs["blocks"]
                assert "Winner: <@U1>" in updated_blocks[2]["text"]["text"]
                assert all(b["type"] != "actions" for b in updated_blocks)
                # already drawn: entries refused
                await spawn.on_raffle_enter(
                    AsyncMock(), body2, {"value": raffle_id}, AsyncMock(), respond
                )
                assert "already been drawn" in respond.call_args.kwargs["text"]

            db.add_ban("U_BANNED")
            await spawn.on_raffle_enter(
                AsyncMock(),
                {"user": {"id": "U_BANNED"}, "channel": {"id": "C_HERE"}},
                {"value": raffle_id},
                AsyncMock(),
                respond,
            )

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_raffle", {"title": "x"})
            == "spawn a raffle message"
        )
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()


def test_spawn_counter_add_increment_reset_and_permissions(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", is_admin=lambda user: user == "U_ADMIN"
    )
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "17.1"})
            ) as send:
                result = await box.execute(
                    "spawn_counter",
                    {"title": "Hackers signed up", "goal": 5},
                    ctx,
                )
            assert "spawned counter" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "0* / 5" in blocks[1]["text"]["text"]
            add_el = blocks[2]["elements"][0]
            assert add_el["action_id"] == spawn.COUNTER_ADD_ACTION
            counter_id = add_el["value"]
            assert blocks[2]["elements"][1]["action_id"] == spawn.COUNTER_RESET_ACTION

            respond = AsyncMock()
            body = {"user": {"id": "U1"}, "channel": {"id": "C_HERE"}}
            with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
                await spawn.on_counter_add(
                    AsyncMock(), body, {"value": counter_id}, AsyncMock(), respond
                )
                await spawn.on_counter_add(
                    AsyncMock(), body, {"value": counter_id}, AsyncMock(), respond
                )
            assert "counted - *2* total" in respond.call_args.kwargs["text"]
            updated = edit.call_args.kwargs["blocks"][1]["text"]["text"]
            assert "*2* / 5" in updated

            # random user can't reset; creator/admin can
            await spawn.on_counter_reset(
                AsyncMock(), body, {"value": counter_id}, AsyncMock(), respond
            )
            assert "only the counter creator or an admin" in respond.call_args.kwargs["text"]
            assert db.counter(counter_id)["count"] == 2
            await spawn.on_counter_reset(
                AsyncMock(),
                {"user": {"id": "U_ADMIN"}, "channel": {"id": "C_HERE"}},
                {"value": counter_id},
                AsyncMock(),
                respond,
            )
            assert "reset the counter to 0" in respond.call_args.kwargs["text"]
            assert db.counter(counter_id)["count"] == 0
            db.add_ban("U_BANNED")
            await spawn.on_counter_add(
                AsyncMock(),
                {"user": {"id": "U_BANNED"}, "channel": {"id": "C_HERE"}},
                {"value": counter_id},
                AsyncMock(),
                respond,
            )
            assert db.counter(counter_id)["count"] == 0

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_counter", {"title": "x"})
            == "spawn a live counter message"
        )
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()


def test_spawn_suggestion_box_posts_anonymous_submission(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "16.1"})
            ) as send:
                result = await box.execute(
                    "spawn_suggestion_box",
                    {
                        "title": "Ideas",
                        "prompt": "What should we build?",
                        "destination_channel": "C_IDEAS",
                    },
                    ctx,
                )
            assert "spawned suggestion box" in result
            assert "anonymous suggestions go to <#C_IDEAS>" in result
            element = send.call_args.kwargs["blocks"][0]["elements"][0]
            form_id = element["value"]
            row = db.form(form_id)
            assert row["anonymous"] == 1
            assert row["destination_channel_id"] == "C_IDEAS"
            view = spawn.form_modal_view(row)
            assert view["blocks"][0]["label"]["text"] == "What should we build?"

            client = AsyncMock()
            ack = AsyncMock()
            with patch(
                "bot.features.spawn.post", AsyncMock(return_value={"ts": "16.2"})
            ) as posted, patch(
                "bot.features.spawn.post_ephemeral", AsyncMock(return_value=True)
            ) as ephemeral:
                await spawn.on_form_submit(
                    ack,
                    {"user": {"id": "U9"}},
                    {
                        "private_metadata": view["private_metadata"],
                        "state": {
                            "values": {"f0": {"value": {"value": "more buttons"}}}
                        },
                    },
                    client,
                )
            ack.assert_awaited_once_with()
            rows = db.form_submissions(form_id)
            assert len(rows) == 1
            assert rows[0]["user_id"] == ""
            assert "more buttons" in rows[0]["answers_json"]
            posted_blocks = posted.call_args.kwargs["blocks"]
            assert "from <@" not in posted_blocks[0]["text"]["text"]
            assert "U9" not in posted_blocks[0]["text"]["text"]
            assert "more buttons" in posted_blocks[1]["text"]["text"]
            assert ephemeral.call_args.args[2] == "U9"

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_suggestion_box", {})
            == "spawn an anonymous suggestion box message"
        )
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_form_button_open_submit_validation_and_storage(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            ctx.client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "1.1"})
            ctx.client.chat_postEphemeral.return_value = {"message_ts": "1.1"}
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "15.1"})
            ) as send:
                result = await box.execute(
                    "spawn_form_button",
                    {
                        "title": "Feedback form",
                        "description": "tell us what you think",
                        "text": "open the form",
                        "label": "open feedback",
                        "fields": [
                            {"label": "Name"},
                            {"label": "Details", "type": "long", "required": False},
                        ],
                        "destination_channel": "C_DEST",
                        "channel": "C_HERE",
                    },
                    ctx,
                )
            assert "spawned form button" in result
            assert "submissions go to <#C_DEST>" in result
            blocks = send.call_args.kwargs["blocks"]
            assert blocks[0]["text"]["text"] == "open the form"
            element = blocks[1]["elements"][0]
            assert element["action_id"] == spawn.FORM_OPEN_ACTION
            assert element["text"]["text"] == "open feedback"
            form_id = element["value"]
            row = db.form(form_id)
            assert row["destination_channel_id"] == "C_DEST"
            assert row["message_ts"] == "15.1"

            respond = AsyncMock()
            client = AsyncMock()
            await spawn.on_form_open(
                AsyncMock(),
                {"user": {"id": "U1"}, "trigger_id": "trig"},
                {"value": form_id},
                client,
                respond,
            )
            view = client.views_open.call_args.kwargs["view"]
            assert view["callback_id"] == spawn.FORM_MODAL_CALLBACK
            assert view["title"]["text"] == "Feedback form"
            assert view["blocks"][0]["text"]["text"] == "tell us what you think"
            assert view["blocks"][1]["label"]["text"] == "Name"
            assert "optional" not in view["blocks"][1]
            assert view["blocks"][2]["optional"] is True
            assert view["blocks"][2]["element"]["multiline"] is True

            # required field missing returns Slack validation errors and stores nothing
            ack = AsyncMock()
            await spawn.on_form_submit(
                ack,
                {"user": {"id": "U1"}},
                {"private_metadata": view["private_metadata"], "state": {"values": {}}},
                client,
            )
            ack.assert_awaited_once_with(
                response_action="errors", errors={"f0": "This field is required."}
            )
            assert db.form_submissions(form_id) == []

            # valid submission stores and posts to the destination channel
            ack = AsyncMock()
            with patch(
                "bot.features.spawn.post", AsyncMock(return_value={"ts": "15.2"})
            ) as posted, patch(
                "bot.features.spawn.post_ephemeral", AsyncMock(return_value=True)
            ) as ephemeral:
                await spawn.on_form_submit(
                    ack,
                    {"user": {"id": "U1"}},
                    {
                        "private_metadata": view["private_metadata"],
                        "state": {
                            "values": {
                                "f0": {"value": {"value": "Alice"}},
                                "f1": {"value": {"value": "looks good"}},
                            }
                        },
                    },
                    client,
                )
            ack.assert_awaited_once_with()
            rows = db.form_submissions(form_id)
            assert len(rows) == 1
            assert rows[0]["user_id"] == "U1"
            assert "Alice" in rows[0]["answers_json"]
            assert posted.call_args.args[1] == "C_DEST"
            blocks = posted.call_args.kwargs["blocks"]
            assert "from <@U1>" in blocks[0]["text"]["text"]
            assert "Alice" in blocks[1]["text"]["text"]
            assert "looks good" in blocks[2]["text"]["text"]
            assert "submitted - thanks!" in ephemeral.call_args.args[3]

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_form_button", {"title": "Feedback"})
            == "spawn a modal form button message"
        )
    finally:
        runtime.db = old_db
        db.close()


def test_form_submission_rate_limit_and_long_answer_storage(tmp_path):
    db = _db(tmp_path)
    old_db = runtime.db
    runtime.db = db
    try:
        form_id = spawn.create_form(
            db,
            channel_id="C1",
            destination_channel_id="C2",
            title="Long",
            description="",
            message_text="",
            button_label="open",
            fields=[{"label": "Answer", "type": "long", "required": True, "placeholder": ""}],
            anonymous=False,
            created_by="U_OWNER",
        )
        long_answer = "a & <b> " * 600
        db.add_form_submission(
            form_id, "U1", [{"label": "A & B", "value": long_answer}], "summary"
        )
        rows = db.form_submissions(form_id)
        stored = json.loads(rows[0]["answers_json"])
        assert len(stored) == 1 and len(stored[0]["value"]) == 4000
        row = db.form(form_id)
        _, blocks = spawn._form_response_blocks(
            row,
            [{"label": f"Field {i}", "value": long_answer} for i in range(5)],
            "U1",
        )
        all_text = "\n".join(block["text"]["text"] for block in blocks)
        assert all(f"*Field {i}*" in all_text for i in range(5))
        assert "&amp;" in all_text
        assert "…" not in all_text  # complete content, split instead of dropped

        # 10 recent submissions hit the rate limit before the 11th is stored
        for i in range(9):
            db.add_form_submission(form_id, f"U{i + 2}", [{"label": "A", "value": "x"}], "s")
        before = len(db.form_submissions(form_id))
        ack = AsyncMock()
        view = {
            "private_metadata": json.dumps({"form_id": form_id}),
            "state": {"values": {"f0": {"value": {"value": "new"}}}},
        }
        with patch("bot.features.spawn.post_ephemeral", AsyncMock(return_value=True)) as ep:
            asyncio.run(
                spawn.on_form_submit(
                    ack,
                    {"user": {"id": "U9"}},
                    view,
                    AsyncMock(),
                )
            )
        ack.assert_awaited_once_with()
        assert "too many responses" in ep.call_args.args[3]
        assert len(db.form_submissions(form_id)) == before
    finally:
        runtime.db = old_db
        db.close()


def test_form_delivery_failure_reports_and_retries(tmp_path):
    db = _db(tmp_path)
    old_db = runtime.db
    runtime.db = db
    try:
        form_id = spawn.create_form(
            db,
            channel_id="C1",
            destination_channel_id="C2",
            title="Feedback",
            description="",
            message_text="",
            button_label="open",
            fields=[{"label": "Note", "type": "short", "required": True, "placeholder": ""}],
            anonymous=False,
            created_by="U1",
        )
        row = db.form(form_id)
        view = spawn.form_modal_view(row)
        assert view["blocks"][0]["element"]["max_length"] == 300
        with pytest.raises(ValueError):
            spawn.create_form(
                db,
                channel_id="C1",
                destination_channel_id="C1",
                title="huge",
                description="",
                message_text="",
                button_label="open",
                fields=[{"label": "x" * 30000, "type": "short", "required": True, "placeholder": ""}],
                anonymous=False,
                created_by="U1",
            )
        ack = AsyncMock()
        state = {
            "private_metadata": view["private_metadata"],
            "state": {"values": {"f0": {"value": {"value": "hello"}}}},
        }
        with patch("bot.features.spawn.post", AsyncMock(return_value=None)), patch(
            "bot.features.spawn.post_ephemeral", AsyncMock(return_value=True)
        ) as ephemeral:
            asyncio.run(
                spawn.on_form_submit(ack, {"user": {"id": "U1"}}, state, AsyncMock())
            )
        assert "response was saved" in ephemeral.call_args.args[3]
        assert "submitted - thanks!" not in ephemeral.call_args.args[3]
        rows = db.form_submissions(form_id)
        assert rows[0]["delivered"] == 0
        assert rows[0]["delivery_attempts"] == 1

        client = AsyncMock()
        with patch(
            "bot.features.spawn.post", AsyncMock(return_value={"ts": "21.1"})
        ) as posted:
            assert asyncio.run(spawn.retry_form_deliveries(client)) == 1
        assert posted.call_args.args[1] == "C2"
        rows = db.form_submissions(form_id)
        assert rows[0]["delivered"] == 1
        assert asyncio.run(spawn.retry_form_deliveries(client)) == 0
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_claim_button_and_toggle_handler(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "14.1"})
            ) as send:
                result = await box.execute(
                    "spawn_claim_button",
                    {"title": "Make the slides", "description": "due Friday"},
                    ctx,
                )
            assert "spawned claim button" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "*Unclaimed*" in blocks[1]["text"]["text"]
            element = blocks[2]["elements"][0]
            assert element["action_id"] == spawn.CLAIM_TOGGLE_ACTION
            claim_id = element["value"]

            respond = AsyncMock()
            body = {"user": {"id": "U1"}, "channel": {"id": "C_HERE"}}
            with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
                await spawn.on_claim_toggle(
                    AsyncMock(), body, {"value": claim_id}, AsyncMock(), respond
                )
            assert "you claimed *Make the slides*" in respond.call_args.kwargs["text"]
            status = edit.call_args.kwargs["blocks"][1]["text"]["text"]
            assert "Claimed by <@U1>" in status
            # someone else can't steal it
            await spawn.on_claim_toggle(
                AsyncMock(),
                {"user": {"id": "U2"}, "channel": {"id": "C_HERE"}},
                {"value": claim_id},
                AsyncMock(),
                respond,
            )
            assert "already claimed by <@U1>" in respond.call_args.kwargs["text"]
            # same user releases it
            await spawn.on_claim_toggle(
                AsyncMock(), body, {"value": claim_id}, AsyncMock(), respond
            )
            assert "released *Make the slides*" in respond.call_args.kwargs["text"]
            assert db.claim_button(claim_id)["claimed_by"] is None

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_claim_button", {"title": "x"})
            == "spawn a claim button message"
        )
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_signup_auto_closes_at_deadline(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "20.1"})
            ) as send:
                result = await box.execute(
                    "spawn_signup",
                    {"title": "Deadline", "closes_at": "in 2h"},
                    ctx,
                )
            assert "spawned signup" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "closes <t:" in blocks[1]["text"]["text"]
            assert ":f|" in blocks[1]["text"]["text"]  # timestamp, format, fallback
            signup_id = db._one("SELECT id FROM spawn_signups")["id"]
            row = db.signup(signup_id)
            assert row["closes_at"] is not None and row["closed"] == 0

            # force the deadline into the past and run the scheduler hook
            db._execute(
                "UPDATE spawn_signups SET closes_at = ? WHERE id = ?",
                (1.0, signup_id),
            )
            client = AsyncMock()
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ) as edit:
                closed = await spawn.close_expired_signups(client)
            assert closed == 1
            assert db.signup(signup_id)["closed"] == 1
            assert "closed" in edit.call_args.kwargs["blocks"][1]["text"]["text"]
            assert all(
                block["type"] != "actions"
                for block in edit.call_args.kwargs["blocks"]
            )
            # future signup untouched
            future_id = spawn.create_signup(
                db,
                channel_id="C1",
                title="Future",
                closes_at=__import__("time").time() + 3600,
                created_by="U1",
            )
            assert await spawn.close_expired_signups(client) == 0
            assert db.signup(future_id)["closed"] == 0
            bad = await box.execute(
                "spawn_signup",
                {"title": "Bad", "closes_at": "2020-01-01 09:00"},
                ctx,
            )
            assert "past" in bad

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_signup_deadline_enforced_and_refresh_queue_retries(tmp_path):
    db = _db(tmp_path)
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", is_admin=lambda user: user == "U_ADMIN"
    )
    try:
        async def run():
            signup_id = spawn.create_signup(
                db,
                channel_id="C1",
                title="Due",
                capacity=1,
                waitlist=True,
                closes_at=1.0,
                created_by="U_OWNER",
            )
            respond = AsyncMock()
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ), patch(
                "bot.features.spawn._refresh_signup_message",
                AsyncMock(return_value=True),
            ):
                await spawn.on_signup_join(
                    AsyncMock(),
                    {"user": {"id": "U2"}, "channel": {"id": "C1"}},
                    {"value": signup_id},
                    AsyncMock(),
                    respond,
                )
            assert "that signup is closed" in respond.call_args.kwargs["text"]
            assert db.signup(signup_id)["closed"] == 1
            assert db.signup_members(signup_id) == []
            # leave at deadline also refuses and doesn't promote
            signup2 = spawn.create_signup(
                db,
                channel_id="C1",
                title="Due2",
                capacity=1,
                waitlist=True,
                closes_at=1.0,
                created_by="U_OWNER",
            )
            db._execute(
                "INSERT INTO spawn_signup_members (signup_id, user_id, created_at) "
                "VALUES (?, 'U1', '2026-01-01T00:00:00+00:00')",
                (signup2,),
            )
            db._execute(
                "INSERT INTO spawn_signup_waitlist (signup_id, user_id, created_at) "
                "VALUES (?, 'U3', '2026-01-01T00:00:00+00:00')",
                (signup2,),
            )
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ):
                await spawn.on_signup_leave(
                    AsyncMock(),
                    {"user": {"id": "U1"}, "channel": {"id": "C1"}},
                    {"value": signup2},
                    AsyncMock(),
                    respond,
                )
            assert "that signup is closed" in respond.call_args.kwargs["text"]
            assert db.signup_waitlist(signup2) == ["U3"]
            assert db.signup_members(signup2) == ["U1"]

            # scheduler closes due signup; failed card edit queues and retries
            signup3 = spawn.create_signup(
                db,
                channel_id="C1",
                title="Due3",
                closes_at=1.0,
                created_by="U_OWNER",
            )
            db.set_signup_message(signup3, "C1", "3.3")
            client = AsyncMock()
            with patch("bot.features.spawn.update", AsyncMock(return_value=False)):
                assert await spawn.close_expired_signups(client) == 1
            assert db.signup(signup3)["closed"] == 1
            assert [row["item_id"] for row in db.queued_refreshes("signup")] == [
                signup3
            ]
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ) as edit:
                await spawn.close_expired_signups(client)
            assert db.queued_refreshes("signup") == []
            assert edit.await_count == 1

        asyncio.run(run())
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()


def test_signup_waitlist_adds_and_promotes(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "19.1"})
            ):
                result = await box.execute(
                    "spawn_signup",
                    {"title": "Workshop", "capacity": 1, "waitlist": True},
                    ctx,
                )
            assert "waitlist" in result
            signup_id = db._one("SELECT id FROM spawn_signups")["id"]
            assert db.signup(signup_id)["waitlist"] == 1

            respond = AsyncMock()
            body1 = {"user": {"id": "U1"}, "channel": {"id": "C_HERE"}}
            body2 = {"user": {"id": "U2"}, "channel": {"id": "C_HERE"}}
            with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
                await spawn.on_signup_join(
                    AsyncMock(), body1, {"value": signup_id}, AsyncMock(), respond
                )
                assert "you're signed up" in respond.call_args.kwargs["text"]
                await spawn.on_signup_join(
                    AsyncMock(), body2, {"value": signup_id}, AsyncMock(), respond
                )
                assert "you're on the waitlist" in respond.call_args.kwargs["text"]
                blocks = edit.call_args.kwargs["blocks"]
                assert "Waitlist (1)" in blocks[2]["text"]["text"]
                assert "<@U2>" in blocks[2]["text"]["text"]
                assert db.signup_members(signup_id) == ["U1"]
                assert db.signup_waitlist(signup_id) == ["U2"]
                # duplicate waitlist join is refused
                await spawn.on_signup_join(
                    AsyncMock(), body2, {"value": signup_id}, AsyncMock(), respond
                )
                assert "already on the waitlist" in respond.call_args.kwargs["text"]
                # U1 leaves -> U2 auto-promoted
                await spawn.on_signup_leave(
                    AsyncMock(), body1, {"value": signup_id}, AsyncMock(), respond
                )
                assert "removed you from *Workshop*" in respond.call_args.kwargs["text"]
                assert db.signup_members(signup_id) == ["U2"]
                assert db.signup_waitlist(signup_id) == []
                # U2 joins waitlist for another? U3 waitlists then leaves
                await spawn.on_signup_join(
                    AsyncMock(),
                    {"user": {"id": "U3"}, "channel": {"id": "C_HERE"}},
                    {"value": signup_id},
                    AsyncMock(),
                    respond,
                )
                assert db.signup_waitlist(signup_id) == ["U3"]
                await spawn.on_signup_leave(
                    AsyncMock(),
                    {"user": {"id": "U3"}, "channel": {"id": "C_HERE"}},
                    {"value": signup_id},
                    AsyncMock(),
                    respond,
                )
                assert "removed you from the waitlist" in respond.call_args.kwargs["text"]
                assert db.signup_waitlist(signup_id) == []

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_signup_close_button_permissions_and_closed_state(tmp_path):
    db = _db(tmp_path)
    signup_id = spawn.create_signup(
        db, channel_id="C1", title="Game night", created_by="U_OWNER"
    )
    db.set_signup_message(signup_id, "C1", "7.7")
    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        owner_user_id="U_OWNER", is_admin=lambda user: user == "U_ADMIN"
    )
    try:
        async def run():
            respond = AsyncMock()
            ack = AsyncMock()
            body = {"user": {"id": "U_RANDOM"}, "channel": {"id": "C1"}, "message": {"ts": "7.7"}}
            with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
                await spawn.on_signup_close(
                    ack, body, {"value": signup_id}, AsyncMock(), respond
                )
                assert "only the signup creator or an admin" in respond.call_args.kwargs["text"]
                assert db.signup(signup_id)["closed"] == 0
                body_owner = {**body, "user": {"id": "U_OWNER"}}
                await spawn.on_signup_close(
                    ack, body_owner, {"value": signup_id}, AsyncMock(), respond
                )
                assert "closed *Game night*" in respond.call_args.kwargs["text"]
                assert db.signup(signup_id)["closed"] == 1
                blocks = edit.call_args.kwargs["blocks"]
                assert "closed" in blocks[1]["text"]["text"]
                assert len(blocks) == 2  # no buttons after closing
                # joining after close is refused
                await spawn.on_signup_join(
                    ack, body_owner, {"value": signup_id}, AsyncMock(), respond
                )
                assert "that signup is closed" in respond.call_args.kwargs["text"]
                assert db.signup_members(signup_id) == []

            # an authorized repeat close click repairs the card
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ) as edit:
                await spawn.on_signup_close(
                    ack, body_owner, {"value": signup_id}, AsyncMock(), respond
                )
            assert "already closed" in respond.call_args.kwargs["text"]
            assert edit.await_count == 1

            # open board shows a close button
            signup2 = spawn.create_signup(db, channel_id="C1", title="Open", created_by="U1")
            _, blocks = spawn.signup_message(db, signup2)
            assert any(
                el["action_id"] == spawn.SIGNUP_CLOSE_ACTION
                for block in blocks
                if block["type"] == "actions"
                for el in block["elements"]
            )

        asyncio.run(run())
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()


def test_spawn_shift_board_and_claim_handlers(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "7.1"})
            ) as send:
                result = await box.execute(
                    "spawn_shift_board",
                    {
                        "title": "Hack night crew",
                        "slots": [
                            {"label": "Setup", "capacity": 1},
                            {"label": "Cleanup", "capacity": 2},
                        ],
                    },
                    ctx,
                )
            assert "spawned shift board" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "1/1" not in blocks[0]["text"]["text"]  # header only
            assert "open" in blocks[1]["text"]["text"]
            assert "open" in blocks[2]["text"]["text"]
            claim_buttons = blocks[3]["elements"]
            assert [b["action_id"] for b in claim_buttons] == [
                f"{spawn.SHIFT_CLAIM_ACTION}_0",
                f"{spawn.SHIFT_CLAIM_ACTION}_1",
            ]
            assert claim_buttons[0]["value"].endswith(":0")
            board_id = claim_buttons[0]["value"].rsplit(":", 1)[0]
            assert blocks[4]["elements"][0]["action_id"] == spawn.SHIFT_LEAVE_ACTION
            row = db.shift_board(board_id)
            assert row["message_ts"] == "7.1"

            async def claim(user, idx):
                await spawn.on_shift_claim(
                    AsyncMock(),
                    {"user": {"id": user}, "channel": {"id": "C_HERE"}},
                    {"value": f"{board_id}:{idx}"},
                    AsyncMock(),
                    respond,
                )

            respond = AsyncMock()
            with patch(
                "bot.features.spawn.update", AsyncMock(return_value=True)
            ) as edit:
                await claim("U1", 0)
                assert "claimed *Setup*" in respond.call_args.kwargs["text"]
                assert edit.await_count == 1
                await claim("U2", 0)
                assert "*Setup* is full" in respond.call_args.kwargs["text"]
                await claim("U1", 1)
                assert "moved you to *Cleanup*" in respond.call_args.kwargs["text"]
                roster = edit.call_args.kwargs["blocks"][2]["text"]["text"]
                assert "<@U1>" in roster and "1/2" in roster
                await spawn.on_shift_leave(
                    AsyncMock(),
                    {"user": {"id": "U1"}, "channel": {"id": "C_HERE"}},
                    {"value": board_id},
                    AsyncMock(),
                    respond,
                )
                assert "released your slot" in respond.call_args.kwargs["text"]
                assert db.shift_claims(board_id) == []
                db.add_ban("U_BANNED")
                await spawn.on_shift_claim(
                    AsyncMock(),
                    {"user": {"id": "U_BANNED"}, "channel": {"id": "C_HERE"}},
                    {"value": f"{board_id}:0"},
                    AsyncMock(),
                    respond,
                )
                assert db.shift_claims(board_id) == []

        asyncio.run(run())
        assert (
            approvals.approval_reason(
                "spawn_shift_board", {"title": "Hack night crew"}
            )
            == "spawn a shift board message"
        )
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_signup_posts_board_and_binds_message(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db, thread_ts="9.9")
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "7.7"})
            ) as send:
                result = await box.execute(
                    "spawn_signup",
                    {
                        "title": "Game night <@U1>",
                        "description": "bring snacks",
                        "capacity": 2,
                    },
                    ctx,
                )
            assert "spawned signup" in result
            assert "cap 2" in result
            kwargs = send.call_args.kwargs
            assert kwargs["thread_ts"] is None
            blocks = kwargs["blocks"]
            assert "Game night &lt;@U1&gt;" in blocks[0]["text"]["text"]
            assert "bring snacks" in blocks[0]["text"]["text"]
            assert "0/2 signed up" in blocks[1]["text"]["text"]
            buttons = blocks[2]["elements"]
            assert buttons[0]["action_id"] == spawn.SIGNUP_JOIN_ACTION
            signup_id = buttons[0]["value"]
            row = db.signup(signup_id)
            assert row["channel_id"] == "C_HERE"
            assert row["message_ts"] == "7.7"
            assert row["capacity"] == 2

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_signup_clicks_update_roster_and_respect_capacity(tmp_path):
    db = _db(tmp_path)
    signup_id = spawn.create_signup(
        db,
        channel_id="C1",
        title="Game night",
        capacity=1,
        created_by="U_OWNER",
    )
    db.set_signup_message(signup_id, "C1", "7.7")
    old = runtime.db
    runtime.db = db
    try:
        respond = AsyncMock()
        ack = AsyncMock()
        body = {"user": {"id": "U1"}, "channel": {"id": "C1"}, "message": {"ts": "7.7"}}
        with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
            asyncio.run(
                spawn.on_signup_join(
                    ack, body, {"value": signup_id}, AsyncMock(), respond
                )
            )
            assert "signed up for *Game night*" in respond.call_args.kwargs["text"]
            updated_blocks = edit.call_args.kwargs["blocks"]
            assert "<@U1>" in updated_blocks[1]["text"]["text"]
            assert "1/1 signed up" in updated_blocks[1]["text"]["text"]

            # full: second person is refused, roster unchanged
            body2 = {"user": {"id": "U2"}, "channel": {"id": "C1"}, "message": {"ts": "7.7"}}
            asyncio.run(
                spawn.on_signup_join(
                    ack, body2, {"value": signup_id}, AsyncMock(), respond
                )
            )
            assert "is full right now" in respond.call_args.kwargs["text"]
            assert db.signup_members(signup_id) == ["U1"]

            # same person again
            asyncio.run(
                spawn.on_signup_join(
                    ack, body, {"value": signup_id}, AsyncMock(), respond
                )
            )
            assert "already signed up" in respond.call_args.kwargs["text"]

            # leave updates the roster and frees the spot
            asyncio.run(
                spawn.on_signup_leave(
                    ack, body, {"value": signup_id}, AsyncMock(), respond
                )
            )
            assert "removed you from *Game night*" in respond.call_args.kwargs["text"]
            assert db.signup_members(signup_id) == []
            assert db.join_signup(signup_id, "U2") == "added"

        assert (
            approvals.approval_reason("spawn_signup", {"title": "Game night"})
            == "spawn a signup button message"
        )
    finally:
        runtime.db = old
        db.close()


def test_spawn_checkin_posts_button(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "8.8"})
            ) as send:
                result = await box.execute(
                    "spawn_checkin",
                    {"title": "Read the handbook", "description": "then press"},
                    ctx,
                )
            assert "spawned check-in" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "Read the handbook" in blocks[0]["text"]["text"]
            assert "0 checked in" in blocks[1]["text"]["text"]
            assert blocks[2]["elements"][0]["action_id"] == spawn.CHECKIN_ACTION
            checkin_id = blocks[2]["elements"][0]["value"]
            row = db.checkin(checkin_id)
            assert row["channel_id"] == "C_HERE"
            assert row["message_ts"] == "8.8"

        asyncio.run(run())
    finally:
        runtime.db = old
        db.close()


def test_checkin_toggle_updates_roster(tmp_path):
    db = _db(tmp_path)
    checkin_id = spawn.create_checkin(
        db, channel_id="C1", title="Standup", created_by="U_OWNER"
    )
    db.set_checkin_message(checkin_id, "C1", "8.8")
    old = runtime.db
    runtime.db = db
    try:
        ack = AsyncMock()
        respond = AsyncMock()
        body = {
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "8.8"},
        }
        with patch("bot.features.spawn.update", AsyncMock(return_value=True)) as edit:
            asyncio.run(
                spawn.on_checkin_toggle(
                    ack, body, {"value": checkin_id}, AsyncMock(), respond
                )
            )
            assert "checked in for *Standup*" in respond.call_args.kwargs["text"]
            roster = edit.call_args.kwargs["blocks"][1]["text"]["text"]
            assert "<@U1>" in roster and "1 checked in" in roster
            assert db.checkin_members(checkin_id) == ["U1"]

            asyncio.run(
                spawn.on_checkin_toggle(
                    ack, body, {"value": checkin_id}, AsyncMock(), respond
                )
            )
            assert "removed your check-in" in respond.call_args.kwargs["text"]
            assert db.checkin_members(checkin_id) == []
            roster = edit.call_args.kwargs["blocks"][1]["text"]["text"]
            assert "0 checked in" in roster

        assert (
            approvals.approval_reason("spawn_checkin", {"title": "Standup"})
            == "spawn a check-in button message"
        )
    finally:
        runtime.db = old
        db.close()


def test_spawn_link_button_validates_url_and_posts(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            for bad in ("http://example.com", "javascript:alert(1)", "not a url"):
                out = await box.execute(
                    "spawn_link_button",
                    {"url": bad, "label": "open"},
                    ctx,
                )
                assert "invalid button url" in out, (bad, out)
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "9.1"})
            ) as send:
                result = await box.execute(
                    "spawn_link_button",
                    {
                        "url": "https://example.com/handbook",
                        "label": "open the handbook",
                        "text": "start here",
                    },
                    ctx,
                )
            assert "spawned a link button" in result
            blocks = send.call_args.kwargs["blocks"]
            assert blocks[0]["text"]["text"] == "start here"
            element = blocks[1]["elements"][0]
            assert element["url"] == "https://example.com/handbook"
            assert element["text"]["text"] == "open the handbook"
            assert element["action_id"] == spawn.LINK_ACTION

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_link_button", {"label": "open"})
            == "spawn a link button message"
        )
    finally:
        db.close()


def test_spawn_info_button_posts_and_dms_presser(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "10.1"})
            ) as send:
                result = await box.execute(
                    "spawn_info_button",
                    {
                        "label": "DM me the rules",
                        "body": "be nice {user}, in {channel}. <@U2> <!channel>",
                    },
                    ctx,
                )
            assert "spawned an info button" in result
            blocks = send.call_args.kwargs["blocks"]
            element = blocks[0]["elements"][0]
            assert element["action_id"] == spawn.INFO_ACTION
            info_id = element["value"]
            assert db.info_button(info_id)["body"].startswith("be nice {user}")

            respond = AsyncMock()
            ack = AsyncMock()
            # channel only arrives in container for some interaction payloads
            body = {"user": {"id": "U1"}, "container": {"channel_id": "C9"}}
            with patch(
                "bot.features.spawn.post_as_boi",
                AsyncMock(return_value={"ts": "10.2"}),
            ) as dm:
                await spawn.on_info_open(
                    ack, body, {"value": info_id}, AsyncMock(), respond
                )
            sent = dm.call_args.args[2]
            assert dm.call_args.args[1] == "U1"
            assert "<@U1>" in sent and "<#C9>" in sent
            assert "&lt;@U2&gt;" in sent  # body mentions stay inert
            assert "@channel" in sent  # broadcasts stay disarmed
            assert "sent it to your DMs" in respond.call_args.kwargs["text"]

            # a failed post cleans up the stored payload
            before = len(
                db._all("SELECT * FROM spawn_info_buttons")
            )
            with patch("bot.ai.tools.post", AsyncMock(return_value=None)):
                out = await box.execute(
                    "spawn_info_button",
                    {"label": "x", "body": "y"},
                    ctx,
                )
            assert "slack rejected" in out
            assert len(db._all("SELECT * FROM spawn_info_buttons")) == before

            out = await box.execute(
                "spawn_info_button", {"label": "bad"}, ctx
            )
            assert "body text is required" in out

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_info_button", {"label": "rules"})
            == "spawn an info button message"
        )
    finally:
        runtime.db = old_db
        db.close()


def test_spawn_access_button_requires_access_setup_and_posts(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    old_settings = runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        access_channel_id="C_ACCESS",
        access_panel_text="need access? hit the button",
        owner_user_id="U_OWNER",
    )
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "11.1"})
            ) as send:
                result = await box.execute(
                    "spawn_access_button",
                    {"text": "want in? <!channel>"},
                    ctx,
                )
            assert "spawned an access-request button" in result
            blocks = send.call_args.kwargs["blocks"]
            assert "want in? @channel" in blocks[0]["text"]["text"]
            element = blocks[1]["elements"][0]
            assert element["action_id"] == "access_request"
            assert element["value"] == "panel"
            assert "<@U_OWNER>" in blocks[2]["elements"][0]["text"]

            runtime.db.kv_set("config:tier2", "false")
            out = await box.execute("spawn_access_button", {}, ctx)
            assert "isn't set up" in out

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_access_button", {})
            == "spawn an access-request button message"
        )
    finally:
        runtime.db = old_db
        runtime.settings = old_settings
        db.close()


def test_spawn_invite_button_posts_and_handler_invites(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            with patch(
                "bot.ai.tools.channel_info",
                AsyncMock(return_value={"id": "C_TARGET", "name": "vip"}),
            ), patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "12.1"})
            ) as send:
                result = await box.execute(
                    "spawn_invite_button",
                    {"target_channel": "C_TARGET", "text": "join vip"},
                    ctx,
                )
            assert "spawned an invite button for <#C_TARGET>" in result
            blocks = send.call_args.kwargs["blocks"]
            assert blocks[0]["text"]["text"] == "join vip"
            element = blocks[1]["elements"][0]
            assert element["text"]["text"] == "join #vip"
            assert element["action_id"] == spawn.INVITE_ACTION
            assert element["value"] == "C_TARGET"

            respond = AsyncMock()
            ack = AsyncMock()
            body = {"user": {"id": "U1"}, "channel": {"id": "C1"}}
            old = runtime.user_client
            runtime.user_client = AsyncMock()
            try:
                with patch(
                    "bot.features.spawn.is_channel_member",
                    AsyncMock(return_value=False),
                ), patch(
                    "bot.features.spawn.invite_to_channel",
                    AsyncMock(return_value=(True, None)),
                ) as invite:
                    await spawn.on_invite_join(
                        ack, body, {"value": "C_TARGET"}, AsyncMock(), respond
                    )
                assert "added you to <#C_TARGET>" in respond.call_args.kwargs["text"]
                invite.assert_awaited_once_with(
                    runtime.user_client, "C_TARGET", "U1"
                )
                with patch(
                    "bot.features.spawn.is_channel_member",
                    AsyncMock(return_value=True),
                ), patch(
                    "bot.features.spawn.invite_to_channel",
                    AsyncMock(return_value=(True, None)),
                ) as invite:
                    await spawn.on_invite_join(
                        ack, body, {"value": "C_TARGET"}, AsyncMock(), respond
                    )
                assert "already in <#C_TARGET>" in respond.call_args.kwargs["text"]
                invite.assert_not_awaited()
                with patch(
                    "bot.features.spawn.is_channel_member",
                    AsyncMock(return_value=False),
                ), patch(
                    "bot.features.spawn.invite_to_channel",
                    AsyncMock(return_value=(False, "missing_scope")),
                ):
                    await spawn.on_invite_join(
                        ack, body, {"value": "C_TARGET"}, AsyncMock(), respond
                    )
                assert "write.invites" in respond.call_args.kwargs["text"]
            finally:
                runtime.user_client = old

        asyncio.run(run())
        assert (
            approvals.approval_reason("spawn_invite_button", {"target_channel": "vip"})
            == "spawn a channel-invite button message"
        )
    finally:
        db.close()


def test_invite_button_falls_back_to_bot_client():
    old = (runtime.user_client, runtime.client)
    user_client = AsyncMock()
    user_client.token = "xoxc-user"
    bot_client = AsyncMock()
    bot_client.token = "xoxb-bot"
    runtime.user_client = user_client
    runtime.client = bot_client
    try:
        respond = AsyncMock()
        ack = AsyncMock()
        body = {"user": {"id": "U1"}, "channel": {"id": "C1"}}
        with patch(
            "bot.features.spawn.is_channel_member",
            AsyncMock(return_value=False),
        ), patch(
            "bot.features.spawn.invite_to_channel",
            AsyncMock(side_effect=[(False, "not_in_channel"), (True, None)]),
        ) as invite, patch(
            "bot.features.spawn.ensure_public_member",
            AsyncMock(return_value="joined"),
        ):
            asyncio.run(
                spawn.on_invite_join(
                    ack, body, {"value": "C_TARGET"}, bot_client, respond
                )
            )
        assert "added you to <#C_TARGET>" in respond.call_args.kwargs["text"]
        assert invite.await_count == 2
    finally:
        runtime.user_client, runtime.client = old


def test_manage_bookmarks_list_add_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    client = ctx.bot_client
    client.bookmarks_list.return_value = {
        "bookmarks": [
            {"id": "Bk1", "title": "Handbook", "link": "https://example.com/h", "type": "link"}
        ]
    }
    client.bookmarks_add.return_value = {"bookmark": {"id": "Bk2"}}
    client.bookmarks_remove.return_value = {"ok": True}
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            listed = await box.execute(
                "manage_bookmarks", {"action": "list", "channel": "C1"}, ctx
            )
            assert "Handbook" in listed and "Bk1" in listed

            bad = await box.execute(
                "manage_bookmarks",
                {"action": "add", "title": "evil", "link": "javascript:alert(1)"},
                ctx,
            )
            assert "invalid bookmark link" in bad
            added = await box.execute(
                "manage_bookmarks",
                {
                    "action": "add",
                    "title": "Docs",
                    "link": "https://example.com/docs",
                    "emoji": ":books:",
                },
                ctx,
            )
            assert "added bookmark 'Docs'" in added
            client.bookmarks_add.assert_awaited_once_with(
                channel_id="C_HERE",
                title="Docs",
                type="link",
                link="https://example.com/docs",
                emoji=":books:",
            )
            # title resolves to its id
            edited = await box.execute(
                "manage_bookmarks",
                {
                    "action": "edit",
                    "bookmark_id": "handbook",
                    "title": "Team handbook",
                    "emoji": ":books:",
                },
                ctx,
            )
            assert "updated bookmark 'handbook'" in edited
            client.bookmarks_edit.assert_awaited_once_with(
                channel_id="C_HERE",
                bookmark_id="Bk1",
                title="Team handbook",
                emoji=":books:",
            )
            bad_edit = await box.execute(
                "manage_bookmarks",
                {"action": "edit", "bookmark_id": "handbook", "link": "ftp://x"},
                ctx,
            )
            assert "invalid bookmark link" in bad_edit
            removed = await box.execute(
                "manage_bookmarks",
                {"action": "remove", "bookmark_id": "handbook"},
                ctx,
            )
            assert "removed bookmark 'handbook'" in removed
            client.bookmarks_remove.assert_awaited_once_with(
                channel_id="C_HERE", bookmark_id="Bk1"
            )

        asyncio.run(run())
        assert (
            approvals.approval_reason("manage_bookmarks", {"action": "list"}) is None
        )
        assert (
            approvals.approval_reason(
                "manage_bookmarks", {"action": "add", "title": "Docs"}
            )
            == "change channel bookmarks (add)"
        )
    finally:
        db.close()


def test_manage_snippet_add_list_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    try:
        async def run():
            added = await box.execute(
                "manage_snippet",
                {"action": "add", "name": "?Rules", "body": "be kind, {user}"},
                ctx,
            )
            assert "added snippet `?rules`" in added
            assert db.snippet("rules")["body"] == "be kind, {user}"

            listed = await box.execute(
                "manage_snippet", {"action": "list", "query": "kind"}, ctx
            )
            assert "rules" in listed and "be kind" in listed

            too_long = await box.execute(
                "manage_snippet",
                {"action": "add", "name": "big", "body": "x" * 3001},
                ctx,
            )
            assert "too long" in too_long

            removed = await box.execute(
                "manage_snippet", {"action": "remove", "name": "rules"}, ctx
            )
            assert "removed snippet `?rules`" in removed
            missing = await box.execute(
                "manage_snippet", {"action": "remove", "name": "rules"}, ctx
            )
            assert "no snippet" in missing

        asyncio.run(run())
        assert (
            approvals.approval_reason("manage_snippet", {"action": "list"}) is None
        )
        assert (
            approvals.approval_reason(
                "manage_snippet", {"action": "add", "name": "rules"}
            )
            == "change workspace snippets (add)"
        )
    finally:
        db.close()


def test_spawn_reminder_button_posts_and_sets_reminder(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    old_settings = runtime.settings
    runtime.db = db
    runtime.settings = SimpleNamespace(
        max_reminders=100,
        max_reminders_per_user=25,
        owner_user_id="U_OWNER",
    )
    try:
        async def run():
            bad = await box.execute(
                "spawn_reminder_button",
                {"reminder": "submit", "when": "someday maybe"},
                ctx,
            )
            assert "could not understand" in bad
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "13.1"})
            ) as send:
                result = await box.execute(
                    "spawn_reminder_button",
                    {
                        "reminder": "submit the form",
                        "when": "in 24h",
                        "label": "remind me",
                    },
                    ctx,
                )
            assert "spawned a reminder button" in result
            blocks = send.call_args.kwargs["blocks"]
            element = blocks[0]["elements"][0]
            assert element["action_id"] == spawn.REMINDER_ACTION
            button_id = element["value"]
            assert db.reminder_button(button_id)["when_text"] == "in 24h"

            respond = AsyncMock()
            ack = AsyncMock()
            body = {"user": {"id": "U1"}, "channel": {"id": "C1"}}
            await spawn.on_reminder_set(
                ack, body, {"value": button_id}, AsyncMock(), respond
            )
            reply = respond.call_args.kwargs["text"]
            assert "reminder" in reply and "your DMs" in reply
            rows = db.list_reminders("U1")
            assert len(rows) == 1
            assert rows[0]["text"] == "submit the form"
            assert rows[0]["target"] == "dm:U1"

            before = len(db._all("SELECT * FROM spawn_reminder_buttons"))
            with patch("bot.ai.tools.post", AsyncMock(return_value=None)):
                out = await box.execute(
                    "spawn_reminder_button",
                    {"reminder": "x", "when": "in 1h"},
                    ctx,
                )
            assert "slack rejected" in out
            assert len(db._all("SELECT * FROM spawn_reminder_buttons")) == before

        asyncio.run(run())
        assert (
            approvals.approval_reason(
                "spawn_reminder_button", {"reminder": "x", "when": "in 24h"}
            )
            == "spawn a reminder button message"
        )
    finally:
        runtime.db = old_db
        runtime.settings = old_settings
        db.close()


def test_spawned_handlers_reject_banned_users(tmp_path):
    db = _db(tmp_path)
    db.add_ban("U_BANNED")
    signup_id = spawn.create_signup(
        db, channel_id="C1", title="Game night", created_by="U_OWNER"
    )
    checkin_id = spawn.create_checkin(
        db, channel_id="C1", title="Standup", created_by="U_OWNER"
    )
    info_id = spawn.create_info_button(db, body="hello")
    old_db, old_client = runtime.db, runtime.user_client
    runtime.db = db
    runtime.user_client = AsyncMock()
    try:
        ack = AsyncMock()
        respond = AsyncMock()
        body = {"user": {"id": "U_BANNED"}, "channel": {"id": "C1"}}
        with patch(
            "bot.features.spawn.ensure_usergroup_member", AsyncMock()
        ) as group_add, patch(
            "bot.features.spawn.invite_to_channel", AsyncMock()
        ) as invite, patch(
            "bot.features.spawn.post_as_boi", AsyncMock()
        ) as dm:
            asyncio.run(spawn.on_group_join(ack, body, {"value": "S111"}, AsyncMock(), respond))
            asyncio.run(spawn.on_signup_join(ack, body, {"value": signup_id}, AsyncMock(), respond))
            asyncio.run(spawn.on_checkin_toggle(ack, body, {"value": checkin_id}, AsyncMock(), respond))
            asyncio.run(spawn.on_info_open(ack, body, {"value": info_id}, AsyncMock(), respond))
            asyncio.run(spawn.on_invite_join(ack, body, {"value": "C1"}, AsyncMock(), respond))
        group_add.assert_not_awaited()
        invite.assert_not_awaited()
        dm.assert_not_awaited()
        assert db.signup_members(signup_id) == []
        assert db.checkin_members(checkin_id) == []
        respond.assert_not_awaited()
    finally:
        runtime.db, runtime.user_client = old_db, old_client
        db.close()


def test_manage_bookmarks_reports_read_scope_failure_on_remove(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    ctx.bot_client.bookmarks_list.side_effect = RuntimeError("missing_scope")
    box = Toolbox(ctx.settings, db)
    try:
        out = asyncio.run(
            box.execute(
                "manage_bookmarks",
                {"action": "remove", "bookmark_id": "Handbook"},
                ctx,
            )
        )
        assert "bookmarks:read" in out
    finally:
        db.close()


def test_new_spawn_tools_return_pending_approval_without_token(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db, approval_token="")
    box = Toolbox(ctx.settings, db)
    old_client = runtime.client
    runtime.client = ctx.client
    try:
        ctx.client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "1.1"})
        ctx.client.chat_postEphemeral.return_value = {"message_ts": "1.1"}
        with patch(
            "bot.features.approvals.post",
            AsyncMock(return_value={"ts": "1.1"}),
        ):
            result = asyncio.run(
                box.execute("spawn_signup", {"title": "Game night"}, ctx)
            )
        import json as _json

        data = _json.loads(result)
        assert data["pending_approval"] is True
        action = db.pending_action(data["id"])
        assert action["tool_name"] == "spawn_signup"
        assert action["status"] == "pending"
    finally:
        runtime.client = old_client
        db.close()


def test_spawn_poll_supports_ten_options(tmp_path):
    db = _db(tmp_path)
    ctx = _ctx(db)
    box = Toolbox(ctx.settings, db)
    old_db = runtime.db
    runtime.db = db
    try:
        async def run():
            with patch(
                "bot.ai.tools.post", AsyncMock(return_value={"ts": "5.9"})
            ) as send:
                result = await box.execute(
                    "spawn_poll",
                    {"question": "pick", "options": [f"opt {i}" for i in range(10)]},
                    ctx,
                )
            assert "spawned poll" in result
            blocks = send.call_args.kwargs["blocks"]
            action_blocks = [b for b in blocks if b["type"] == "actions"]
            assert len(action_blocks) == 3  # 5 vote buttons per row + close poll
            ids = [
                e["action_id"]
                for block in action_blocks[:-1]
                for e in block["elements"]
            ]
            assert ids == [f"poll_vote_{i}" for i in range(10)]
            assert action_blocks[-1]["elements"][0]["action_id"] == "poll_close"

        asyncio.run(run())
    finally:
        runtime.db = old_db
        db.close()


def test_form_delivery_migration_backfills_existing_rows(tmp_path):
    import sqlite3

    from bot.db import Database

    path = tmp_path / "old_forms.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE spawn_form_submissions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, form_id TEXT NOT NULL, "
        "user_id TEXT NOT NULL DEFAULT '', answers_json TEXT NOT NULL DEFAULT '[]', "
        "summary TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO spawn_form_submissions (form_id, user_id, answers_json, summary, created_at) "
        "VALUES ('old-form', 'U1', '[]', 'summary', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    db = Database(str(path))
    db.init()
    try:
        rows = db.form_submissions("old-form")
        assert len(rows) == 1
        assert rows[0]["delivered"] == 1
        assert db.pending_form_deliveries() == []
    finally:
        db.close()


def test_refresh_queue_rotates_fairly_and_expires(tmp_path):
    db = _db(tmp_path)
    try:
        for item in ("a", "b", "c"):
            db.queue_refresh("signup", item)
        db.record_refresh_failure("signup", "a")
        assert [row["item_id"] for row in db.queued_refreshes("signup")] == [
            "b",
            "c",
            "a",
        ]
        for _ in range(9):
            db.record_refresh_failure("signup", "a")
        assert [row["item_id"] for row in db.queued_refreshes("signup")] == [
            "b",
            "c",
        ]
    finally:
        db.close()


def test_form_delivery_schema_default_treats_rollback_writes_as_handled(tmp_path):
    import sqlite3

    from bot.db import Database

    path = tmp_path / "rollback_forms.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE spawn_form_submissions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, form_id TEXT NOT NULL, "
        "user_id TEXT NOT NULL DEFAULT '', answers_json TEXT NOT NULL DEFAULT '[]', "
        "summary TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()
    db = Database(str(path))
    db.init()
    try:
        # legacy writer omits delivered; default must mark it handled, not queued
        db._execute(
            "INSERT INTO spawn_form_submissions (form_id, user_id, answers_json, summary, created_at) "
            "VALUES ('legacy', 'U1', '[]', 's', '2026-01-01T00:00:00+00:00')"
        )
        rows = db.form_submissions("legacy")
        assert rows[0]["delivered"] == 1
        assert db.pending_form_deliveries() == []
    finally:
        db.close()


@pytest.mark.parametrize("query", ["S0EXAMPLE1", "@event-pings", "event ping group"])
def test_resolve_ping_group_session_token_falls_back_to_web_lookup(query):
    """Session tokens on Enterprise Grid get an empty usergroups.list."""
    client = AsyncMock()
    client.token = "xoxc-test"
    client.usergroups_list.return_value = {"usergroups": []}
    hit = {"id": "S0EXAMPLE1", "handle": "event-pings", "name": "event ping group"}

    async def run():
        with patch(
            "bot.features.spawn.web_usergroups", AsyncMock(return_value=[hit])
        ):
            group, error = await spawn.resolve_ping_group(client, query)
        assert (group, error) == (hit, "")

    asyncio.run(run())


def test_web_usergroups_only_for_session_tokens_and_hides_disabled():
    async def run():
        client = AsyncMock()
        client.token = "xoxp-test"
        assert await slack_api.web_usergroups(client, "events") == []

        client.token = "xoxc-test"
        client.headers = {"Cookie": "d=x"}
        client.auth_test.return_value = {"team_id": "T1", "enterprise_id": "E1"}
        payload = {
            "ok": True,
            "results": [{"id": "S1", "date_delete": 0}, {"id": "S2", "date_delete": 5}],
        }
        with patch("bot.slack_api._edge_post", AsyncMock(return_value=payload)) as post:
            found = await slack_api.web_usergroups(client, "S0EXAMPLE1")
        assert [g["id"] for g in found] == ["S1"]
        url, body, headers = post.await_args.args
        assert url == "https://edgeapi.slack.com/cache/E1/usergroups/info"
        assert body == {"token": "xoxc-test", "ids": ["S0EXAMPLE1"]}
        assert headers == {"Cookie": "d=x"}

        with patch("bot.slack_api._edge_post", AsyncMock(return_value=payload)) as post:
            await slack_api.web_usergroups(client, "s0example1")
        assert post.await_args.args[1]["ids"] == ["S0EXAMPLE1"]

    asyncio.run(run())


def test_resolve_ping_group_web_fallback_never_guesses():
    client = AsyncMock()
    client.token = "xoxc-test"
    partial = {"id": "S1", "handle": "events-us", "name": "events us"}

    async def run():
        with patch(
            "bot.features.spawn.web_usergroups", AsyncMock(return_value=[partial])
        ) as web:
            client.usergroups_list.return_value = {"usergroups": []}
            group, _ = await spawn.resolve_ping_group(client, "events")
            assert group is None

            web.reset_mock()
            client.usergroups_list.return_value = {
                "usergroups": [partial, {"id": "S2", "handle": "events-eu"}]
            }
            group, _ = await spawn.resolve_ping_group(client, "events")
            assert group is None
            web.assert_not_awaited()

    asyncio.run(run())
