import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.db import Database
from bot.features import mutes, ping_police, threads
from bot.runtime import runtime


def _settings(**overrides):
    values = {
        "owner_user_id": "U_OWNER",
        "usergroup_guard": True,
        "thread_helper": False,
    }
    values.update(overrides)
    ns = SimpleNamespace(**values)
    ns.can_moderate = lambda user: user in {"U_MOD", "U_ADMIN"}
    ns.is_admin = lambda user: user in {"U_ADMIN"}
    return ns


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Database(tmp_path / "test.db")
    db.init()
    client = SimpleNamespace(
        chat_postEphemeral=AsyncMock(return_value={"ok": True}),
        reactions_add=AsyncMock(return_value={"ok": True}),
        conversations_info=AsyncMock(
            return_value={"channel": {"is_member": True, "num_members": 1234}}
        ),
        conversations_replies=AsyncMock(
            return_value={"messages": [{"ts": "1.0", "reply_count": 2}]}
        ),
    )
    user_client = SimpleNamespace(
        usergroups_list=AsyncMock(
            return_value={"usergroups": [{"id": "S0GROUP01", "handle": "everyone-ish"}]}
        ),
        usergroups_users_list=AsyncMock(return_value={"users": ["U1", "U2", "U3"]}),
        conversations_info=AsyncMock(return_value={"channel": {"is_member": True}}),
    )
    saved = {
        name: getattr(runtime, name)
        for name in ("db", "client", "user_client", "settings", "user_id", "bot_user_id", "user_gateway")
    }
    runtime.db = db
    runtime.client = client
    runtime.user_client = user_client
    runtime.settings = _settings()
    runtime.user_id = "U_BOI"
    runtime.bot_user_id = "U_BOT"
    runtime.user_gateway = object()
    monkeypatch.setattr(ping_police, "is_banned", lambda user: user == "U_BANNED")
    ping_police.reset()
    yield SimpleNamespace(db=db, client=client, user_client=user_client)
    ping_police.reset()
    for name, value in saved.items():
        setattr(runtime, name, value)


def _typing(user="U1", channel="C1", thread_ts="1.0"):
    event = {"type": "user_typing", "channel": channel, "user": user, "id": 1}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return event


def _now_ts():
    import time as _time

    return f"{_time.time() + 5:.6f}"


def _command(text, user="U_OWNER", channel="C1"):
    return {"text": text, "user_id": user, "channel_id": channel}


def _said(client):
    return client.chat_postEphemeral.await_args.kwargs["text"]


def test_mentioned_groups_and_render():
    assert ping_police.mentioned_groups("hi <!subteam^S1|@a> and <!subteam^S2> <!subteam^S1>") == ["S1", "S2"]
    assert ping_police.mentioned_groups(None) == []
    text = ping_police.render_warning(None, "S1", 1500)
    assert "1,500 people" in text and text.endswith("(<!subteam^S1>)")
    assert "lots of" in ping_police.render_warning("{count} people", "S1", None)
    channel_text = ping_police.render_warning("ping <!channel> {count}", "channel", 3)
    assert "<!channel>" not in channel_text and channel_text.endswith("3")


def test_typing_in_a_group_pinged_thread_warns_once(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    ping_police.note_message(
        {"channel": "C1", "ts": "1.0", "user": "U9", "text": "<!subteam^S0GROUP01|@x> look"}
    )
    asyncio.run(ping_police.on_typing(_typing()))
    asyncio.run(ping_police.on_typing(_typing()))  # cooldown
    assert env.client.chat_postEphemeral.await_count == 1
    kwargs = env.client.chat_postEphemeral.await_args.kwargs
    assert kwargs["channel"] == "C1" and kwargs["user"] == "U1" and kwargs["thread_ts"] == "1.0"
    assert "3 people" in kwargs["text"]
    stats = env.db.ping_warning_stats("C1")
    assert stats[0]["warned"] == 1 and stats[0]["ignored"] == 0

    # They post anyway: counted as ignored.
    ping_police.note_message({"channel": "C1", "ts": _now_ts(), "thread_ts": "1.0", "user": "U1", "text": "ok"})
    assert env.db.ping_warning_stats("C1")[0]["ignored"] == 1


def test_group_ping_in_a_reply_also_counts(env):
    env.db.set_ping_rule("C1", "S0GROUP01", "careful")
    ping_police.note_message(
        {"channel": "C1", "ts": "3.0", "thread_ts": "1.0", "user": "U9", "text": "<!subteam^S0GROUP01>"}
    )
    asyncio.run(ping_police.on_typing(_typing(thread_ts="1.0")))
    assert _said(env.client).startswith("careful")


def test_no_warning_without_a_rule_or_ping(env):
    ping_police.note_message({"channel": "C1", "ts": "1.0", "user": "U9", "text": "<!subteam^S0GROUP01>"})
    asyncio.run(ping_police.on_typing(_typing()))
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    ping_police.reset()
    asyncio.run(ping_police.on_typing(_typing(thread_ts="9.0")))  # thread never pinged
    asyncio.run(ping_police.on_typing(_typing(thread_ts=None)))  # no channel rule
    assert env.client.chat_postEphemeral.await_count == 0


def test_skips_bots_banned_opted_out_disabled_and_paused(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])
    for user in ("U_BOI", "U_BOT", "U_BANNED"):
        asyncio.run(ping_police.on_typing(_typing(user=user)))
    env.db.opt_out("U_OUT")
    asyncio.run(ping_police.on_typing(_typing(user="U_OUT")))
    env.db.set_ping_rule_enabled("C1", "S0GROUP01", False)
    ping_police.reset()
    asyncio.run(ping_police.on_typing(_typing(user="U2")))
    env.db.set_ping_rule_enabled("C1", "S0GROUP01", True)
    env.db.kv_set(ping_police.ENABLED_KEY, "false")
    ping_police.reset()
    asyncio.run(ping_police.on_typing(_typing(user="U3")))
    assert env.client.chat_postEphemeral.await_count == 0


def test_channel_rule_warns_top_level_typing_with_channel_count(env):
    env.db.set_ping_rule("C1", ping_police.CHANNEL_TARGET, None)
    asyncio.run(ping_police.on_typing(_typing(thread_ts=None)))
    kwargs = env.client.chat_postEphemeral.await_args.kwargs
    assert "thread_ts" not in kwargs
    assert "1,234 members" in kwargs["text"]
    ping_police.note_message({"channel": "C1", "ts": _now_ts(), "user": "U1", "text": "hello all"})
    assert env.db.ping_warning_stats("C1")[0]["ignored"] == 1


def test_failed_ephemeral_releases_the_cooldown(env):
    env.db.set_ping_rule("C1", "S0GROUP01", "x")
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])
    env.client.chat_postEphemeral.side_effect = [RuntimeError("not_in_channel"), {"ok": True}]
    asyncio.run(ping_police.on_typing(_typing()))
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_count == 2
    assert env.db.ping_warning_stats("C1")[0]["warned"] == 1


def test_old_after_reply_dm_stays_quiet_where_a_rule_covers_the_thread(env, monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(threads, "post", post)
    monkeypatch.setattr(threads.channel_rules, "allowed", lambda *_args: True)
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])
    client = SimpleNamespace(
        conversations_history=AsyncMock(return_value={"messages": [{"text": "<!subteam^S0GROUP01>"}]})
    )
    reply = {"user": "U1", "channel": "C1", "channel_type": "channel", "ts": "2.0", "thread_ts": "1.0"}
    asyncio.run(threads.on_message(reply, client))
    assert post.await_count == 0
    env.db.kv_set(ping_police.ENABLED_KEY, "false")
    asyncio.run(threads.on_message(reply, client))
    assert post.await_count == 1


def _reply(**overrides):
    return {"user": "U1", "channel": "C1", "ts": "2.0", "thread_ts": "1.0", "text": "ohh", **overrides}


def test_reply_without_a_typing_event_gets_the_reaction_and_one_warning(env):
    _rule_for_group(env)
    asyncio.run(ping_police.on_message(_reply(), env.client))
    asyncio.run(ping_police.on_message(_reply(ts="3.0"), env.client))
    assert [call.kwargs for call in env.client.reactions_add.await_args_list] == [
        {"channel": "C1", "timestamp": ts, "name": "typing-here-pings-everyone"} for ts in ("2.0", "3.0")
    ]
    assert env.client.chat_postEphemeral.await_count == 1
    kwargs = env.client.chat_postEphemeral.await_args.kwargs
    assert kwargs["user"] == "U1" and kwargs["thread_ts"] == "1.0"


def test_hidden_first_reply_warning_is_repeated_after_the_reply(env):
    _rule_for_group(env)
    asyncio.run(ping_police.on_typing(_typing()))
    asyncio.run(ping_police.on_message(_reply(), env.client))
    assert env.client.chat_postEphemeral.await_count == 2


def test_warning_seen_while_typing_is_not_repeated_after_the_reply(env):
    _rule_for_group(env)
    ping_police.note_message(_reply(user="U9", ts="1.5"))
    asyncio.run(ping_police.on_typing(_typing()))
    asyncio.run(ping_police.on_message(_reply(), env.client))
    assert env.client.chat_postEphemeral.await_count == 1
    assert env.client.reactions_add.await_count == 1


def test_reply_warning_is_counted_and_a_later_reply_marks_it_ignored(env):
    _rule_for_group(env)
    asyncio.run(ping_police.on_message(_reply(), env.client))
    stats = env.db.ping_warning_stats("C1")
    assert [(row["warned"], row["ignored"]) for row in stats] == [(1, 0)]
    asyncio.run(ping_police.on_message(_reply(ts=_now_ts()), env.client))
    stats = env.db.ping_warning_stats("C1")
    assert [(row["warned"], row["ignored"]) for row in stats] == [(1, 1)]


def test_reply_warning_falls_back_to_a_dm_and_only_counts_if_it_lands(env):
    _rule_for_group(env)
    env.client.chat_postEphemeral.side_effect = RuntimeError("user_not_in_channel")
    env.client.chat_postMessage = AsyncMock(side_effect=RuntimeError("cannot_dm_user"))
    asyncio.run(ping_police.on_message(_reply(), env.client))
    assert env.client.chat_postMessage.await_count >= 1
    assert env.db.ping_warning_stats("C1") == []

    env.client.chat_postMessage = AsyncMock(return_value=SimpleNamespace(data={"ok": True, "ts": "5.0"}))
    asyncio.run(ping_police.on_message(_reply(ts="3.0"), env.client))
    assert env.client.chat_postMessage.await_args.kwargs["channel"] == "U1"
    assert env.db.ping_warning_stats("C1")[0]["warned"] == 1


@pytest.mark.parametrize(
    ("seen_reply", "fails", "sends"),
    [(True, False, 1), (False, False, 2), (True, True, 2)],
    ids=["visible", "hidden-first-reply", "failed"],
)
def test_reply_waits_for_a_typing_warning_in_flight(env, seen_reply, fails, sends):
    _rule_for_group(env)
    if seen_reply:
        ping_police.note_message(_reply(user="U9", ts="1.5"))

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_send(**_kwargs):
            if started.is_set():
                return {"ok": True}
            started.set()
            await release.wait()
            if fails:
                raise RuntimeError("ratelimited")
            return {"ok": True}

        env.client.chat_postEphemeral.side_effect = slow_send
        typing = asyncio.create_task(ping_police.on_typing(_typing()))
        await started.wait()
        reply = asyncio.create_task(ping_police.on_message(_reply(), env.client))
        for _ in range(5):
            await asyncio.sleep(0)
        assert env.client.reactions_add.await_count == 1
        assert env.client.chat_postEphemeral.await_count == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(typing, reply), 5)

    asyncio.run(run())
    assert env.client.chat_postEphemeral.await_count == sends
    assert ping_police._pending == {}


def test_muted_channel_is_quiet_inside_threads_too(env):
    _rule_for_group(env)
    mutes.mute(env.db, "C1", None)
    asyncio.run(ping_police.on_typing(_typing()))
    asyncio.run(ping_police.on_message(_reply(), env.client))
    assert env.client.reactions_add.await_count == 0
    assert env.client.chat_postEphemeral.await_count == 0


def test_old_threads_are_forgotten_without_any_warning(env, monkeypatch):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    clock = [1000.0]
    monkeypatch.setattr(ping_police, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    ping_police.note_message(_reply(thread_ts="1.0"))
    clock[0] += ping_police.ACTIVE_THREAD_TTL + 1
    ping_police.note_message(_reply(thread_ts="1.5"))
    assert list(ping_police._active_threads) == [("C1", "1.5")]


def test_failed_reaction_still_warns(env):
    _rule_for_group(env)
    env.client.reactions_add.side_effect = RuntimeError("invalid_name")
    asyncio.run(ping_police.on_message(_reply(), env.client))
    assert env.client.chat_postEphemeral.await_count == 1


@pytest.mark.parametrize(
    "event",
    [
        {"thread_ts": None},
        {"thread_ts": "2.0"},
        {"thread_ts": "9.0"},
        {"bot_id": "B1"},
        {"subtype": "message_changed"},
        {"user": "U_BOI"},
        {"user": "U_BANNED"},
        {"user": "U_OUT"},
        {"text": "# not for you"},
        {"text": "pinging <!subteam^S0GROUP01> on purpose"},
    ],
)
def test_reply_police_leaves_these_alone(env, event):
    _rule_for_group(env)
    env.db.opt_out("U_OUT")
    asyncio.run(ping_police.on_message(_reply(**event), env.client))
    assert env.client.reactions_add.await_count == 0
    assert env.client.chat_postEphemeral.await_count == 0


def test_command_add_list_toggle_remove(env, monkeypatch):
    replies = []

    async def fake_ephemeral(client, channel, user, text, **_):
        replies.append(text)
        return True

    monkeypatch.setattr(ping_police, "post_ephemeral", fake_ephemeral)
    ack = AsyncMock()

    def run(text, **kw):
        asyncio.run(ping_police.cmd_pingpolice(ack, _command(text, **kw), env.client))
        return replies[-1]

    assert "only the owner" in run("list", user="U_RANDOM")
    assert "no ping police rules" in run("")
    assert "added a rule for <!subteam^S0GROUP01>" in run("add @everyone-ish please don't")
    assert env.db.ping_rule("C1", "S0GROUP01")["message"] == "please don't"
    assert "updated" in run("add <!subteam^S0GROUP01|@everyone-ish>")
    assert "couldn't find" in run("add @nope")
    assert "added a rule for the whole channel" in run("add channel", user="U_MOD")
    assert "2 rules" in run("list")
    assert "is off here" in run("off @everyone-ish")
    assert env.db.ping_rule("C1", "S0GROUP01")["enabled"] == 0
    assert "removed" in run("remove channel")
    assert "no rule" in run("remove channel")
    assert "only the owner and admins" in run("pause", user="U_MOD")
    assert "paused" in run("pause", user="U_ADMIN")
    assert not ping_police.enabled(env.db)
    assert "back on" in run("resume")
    assert "run this in the channel" in run("add channel", channel="D1")
    assert "no warnings" in run("stats")


def test_command_add_reports_missing_bots(env, monkeypatch):
    replies = []

    async def fake_ephemeral(client, channel, user, text, **_):
        replies.append(text)
        return True

    monkeypatch.setattr(ping_police, "post_ephemeral", fake_ephemeral)
    env.user_client.conversations_info.return_value = {"channel": {"is_member": False}}
    runtime.user_gateway = None
    asyncio.run(ping_police.cmd_pingpolice(AsyncMock(), _command("add channel"), env.client))
    assert "boi isn't connected" in replies[-1]
    assert "boi isn't in this channel" in replies[-1]


def test_gateway_hands_typing_and_messages_to_ping_police(env, monkeypatch):
    from bot.user_gateway import UserGateway

    typing = AsyncMock()
    noted = []
    monkeypatch.setattr(ping_police, "on_typing", typing)
    monkeypatch.setattr(ping_police, "note_message", noted.append)
    gateway = UserGateway(token="xoxc-test", user_id="U_BOI")
    asyncio.run(gateway._handle_event(_typing()))
    assert typing.await_count == 1
    asyncio.run(
        gateway._handle_event(
            {"type": "message", "channel": "C1", "ts": "1.0", "bot_id": "B1", "text": "<!subteam^S1>"}
        )
    )
    assert noted and noted[0]["ts"] == "1.0"


def test_prune_ping_data_drops_old_rows(env):
    env.db.add_ping_thread_groups("C1", "1.0", ["S1"])
    env.db.record_ping_warnings("C1", "1.0", "U1", ["S1"])
    env.db._execute("UPDATE ping_warnings SET warned_at = '2000-01-01T00:00:00+00:00'")
    env.db._execute("UPDATE ping_threads SET created_at = '2000-01-01T00:00:00+00:00'")
    assert env.db.prune_ping_data(90) == 2
    assert env.db.ping_thread_groups("C1", "1.0") == []


def test_thread_pinged_before_the_rule_existed_still_warns(env):
    ping_police.note_message({"channel": "C1", "ts": "1.0", "user": "U9", "text": "<!subteam^S0GROUP01>"})
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    ping_police.reset()
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_count == 1


def test_a_post_only_marks_warnings_from_before_it(env):
    import time as _time

    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])
    asyncio.run(ping_police.on_typing(_typing()))
    # The same reply delivered again with an old timestamp can't mark the new warning.
    ping_police.note_message({"channel": "C1", "ts": "1000.0", "thread_ts": "1.0", "user": "U1", "text": "x"})
    assert env.db.ping_warning_stats("C1")[0]["ignored"] == 0
    ping_police.note_message(
        {"channel": "C1", "ts": f"{_time.time() + 5:.6f}", "thread_ts": "1.0", "user": "U1", "text": "x"}
    )
    assert env.db.ping_warning_stats("C1")[0]["ignored"] == 1


def test_a_post_during_the_send_counts_as_posted_anyway(env):
    import time as _time

    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])

    async def send(**_kwargs):
        ping_police.note_message(
            {"channel": "C1", "ts": f"{_time.time() + 5:.6f}", "thread_ts": "1.0", "user": "U1", "text": "x"}
        )
        return {"ok": True}

    env.client.chat_postEphemeral.side_effect = send
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.db.ping_warning_stats("C1")[0]["ignored"] == 1


def test_state_change_during_count_lookup_cancels_the_warning(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])

    async def members(**_kwargs):
        env.db.opt_out("U1")
        return {"users": ["U1"]}

    env.user_client.usergroups_users_list.side_effect = members
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_count == 0
    assert env.db.ping_warning_stats("C1") == []


def test_rule_disabled_during_count_lookup_cancels_the_warning(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])

    async def members(**_kwargs):
        env.db.set_ping_rule_enabled("C1", "S0GROUP01", False)
        ping_police._clear_rules()
        return {"users": ["U1"]}

    env.user_client.usergroups_users_list.side_effect = members
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_count == 0
    assert env.db.ping_warning_stats("C1") == []


def test_failed_send_with_a_post_meanwhile_is_not_counted(env):
    import time as _time

    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])

    async def send(**_kwargs):
        ping_police.note_message(
            {"channel": "C1", "ts": f"{_time.time() + 5:.6f}", "thread_ts": "1.0", "user": "U1", "text": "x"}
        )
        raise RuntimeError("not_in_channel")

    env.client.chat_postEphemeral.side_effect = send
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.db.ping_warning_stats("C1") == []


def test_group_pings_are_kept_while_paused(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.kv_set(ping_police.ENABLED_KEY, "false")
    ping_police.note_message({"channel": "C1", "ts": "1.0", "user": "U9", "text": "<!subteam^S0GROUP01>"})
    env.db.kv_set(ping_police.ENABLED_KEY, "true")
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_count == 1


def test_slow_lookup_keeps_the_claim_and_cooldown_starts_after_send(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None)
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_members(**_kwargs):
        started.set()
        await release.wait()
        return {"users": ["U1"]}

    env.user_client.usergroups_users_list.side_effect = slow_members

    async def run():
        first = asyncio.create_task(ping_police.on_typing(_typing()))
        await started.wait()
        # Even after the cooldown would have run out, a second frame waits.
        ping_police._cooldowns.clear()
        await ping_police.on_typing(_typing())
        release.set()
        await first
        await ping_police.on_typing(_typing())

    asyncio.run(run())
    assert env.client.chat_postEphemeral.await_count == 1
    assert not ping_police._pending


def test_rules_for_disabled_groups_can_still_be_removed(env, monkeypatch):
    replies = []

    async def fake_ephemeral(client, channel, user, text, **_):
        replies.append(text)
        return True

    monkeypatch.setattr(ping_police, "post_ephemeral", fake_ephemeral)
    env.db.set_ping_rule("C1", "S0OLDGRP1", None)
    env.user_client.usergroups_list.return_value = {
        "usergroups": [
            {"id": "S0GROUP01", "handle": "everyone-ish"},
            {"id": "S0OLDGRP1", "handle": "old", "date_delete": 1700000000},
        ]
    }
    ack = AsyncMock()
    asyncio.run(ping_police.cmd_pingpolice(ack, _command("add @old"), env.client))
    assert "couldn't find" in replies[-1]
    # add rechecks a disabled group even by id or mention, though it has a rule.
    asyncio.run(ping_police.cmd_pingpolice(ack, _command("add S0OLDGRP1 hi"), env.client))
    assert "couldn't find" in replies[-1]
    asyncio.run(ping_police.cmd_pingpolice(ack, _command("add <!subteam^S0OLDGRP1|@old>"), env.client))
    assert "couldn't find" in replies[-1]
    assert env.db.ping_rule("C1", "S0OLDGRP1")["message"] is None
    asyncio.run(ping_police.cmd_pingpolice(ack, _command("off S0OLDGRP1"), env.client))
    assert "is off here" in replies[-1]
    asyncio.run(ping_police.cmd_pingpolice(ack, _command("remove @old"), env.client))
    assert "removed" in replies[-1]


def test_same_second_post_before_the_warning_does_not_count(env):
    from datetime import datetime, timedelta, timezone

    env.db.record_ping_warnings("C1", "1.0", "U1", ["S1"])
    warned = env.db._one("SELECT warned_at FROM ping_warnings")["warned_at"]
    warned_dt = datetime.fromisoformat(warned)
    earlier = warned_dt - timedelta(microseconds=1)
    assert env.db.mark_ping_warnings_ignored("C1", "1.0", "U1", earlier) == 0
    assert env.db.mark_ping_warnings_ignored("C1", "1.0", "U1", warned_dt + timedelta(milliseconds=1)) == 1
    assert warned_dt.tzinfo == timezone.utc


def _rule_for_group(env):
    env.db.set_ping_rule("C1", "S0GROUP01", None, "U_OWNER")
    env.db.add_ping_thread_groups("C1", "1.0", ["S0GROUP01"])


def test_first_reply_warning_stays_in_thread(env):
    _rule_for_group(env)
    env.client.conversations_replies.return_value = {"messages": [{"ts": "1.0", "reply_count": 0}]}
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.conversations_replies.await_count == 0
    kwargs = env.client.chat_postEphemeral.await_args.kwargs
    assert kwargs["thread_ts"] == "1.0"
    # Slack hides it until the first reply, so it doesn't count as seen.
    assert not ping_police.recently_warned("C1", "1.0", "U1")


def test_warning_stays_in_thread_with_replies(env):
    _rule_for_group(env)
    asyncio.run(ping_police.on_typing(_typing()))
    assert env.client.chat_postEphemeral.await_args.kwargs["thread_ts"] == "1.0"


def test_add_rejects_disabled_group_id_and_handle(env):
    env.user_client.usergroups_list.return_value = {
        "usergroups": [{"id": "S0GONE001", "handle": "old-crew", "date_delete": 1700000000}]
    }
    assert asyncio.run(ping_police.resolve_target("S0GONE001")) is None
    assert asyncio.run(ping_police.resolve_target("@old-crew")) is None
    # Known rules can still be turned off or removed.
    assert (
        asyncio.run(
            ping_police.resolve_target("S0GONE001", known=frozenset({"S0GONE001"}), active_only=False)
        )
        == "S0GONE001"
    )


def test_add_trusts_id_when_lookup_fails(env):
    env.user_client.usergroups_list.side_effect = RuntimeError("ratelimited")
    assert asyncio.run(ping_police.resolve_target("S0NEW0001")) == "S0NEW0001"


def test_resolve_target_normalizes_bare_subteam_id_case(env):
    env.user_client.usergroups_list.side_effect = RuntimeError("ratelimited")
    # a lowercase bare id is normalized so it matches the uppercase id slack sends
    assert asyncio.run(ping_police.resolve_target("s0new0001")) == "S0NEW0001"
    assert (
        asyncio.run(ping_police.resolve_target("s0gone001", known=frozenset({"S0GONE001"}), active_only=False))
        == "S0GONE001"
    )
