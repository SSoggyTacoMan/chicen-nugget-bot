"""Help, status, reminders and tasks as the person typing them sees them."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.db import Database
from bot.features import commands, router, scheduler
from bot.runtime import runtime


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "surface.db"))
    db.init()
    settings = MagicMock()
    settings.bot_name = "nugget"
    settings.owner_user_id = "U_OWNER"
    settings.is_admin.side_effect = lambda user: user in {"U_OWNER", "U_ADMIN"}
    settings.is_moderator.side_effect = lambda user: user == "U_MOD"
    settings.dm_ai_allowed.side_effect = lambda user: user in {"U_OWNER", "U_ADMIN"}
    settings.max_reminders = 100
    settings.max_reminders_per_user = 25
    settings.ai_enabled = True
    settings.ai_allowed.return_value = True
    settings.ai_ambient_channels = frozenset()
    settings.weather_default_location = None
    for key, value in {
        "db": db, "settings": settings, "agent": SimpleNamespace(), "budget": None,
        "client": AsyncMock(), "user_client": None, "started_at": 0.0,
    }.items():
        monkeypatch.setattr(runtime, key, value)
    said: list[str] = []

    async def say(_client, _channel, _user, text, **_kw):
        said.append(text)
        return True

    async def post(_client, _channel, text, **_kw):
        said.append(text)
        return {"ts": "1.0"}

    monkeypatch.setattr(commands, "post_ephemeral", say)
    monkeypatch.setattr(router, "post_ephemeral", say)
    monkeypatch.setattr(commands, "post", post)

    def run(text: str, user: str = "U1", channel: str = "C1") -> str:
        said.clear()
        asyncio.run(
            router.cmd_router(
                AsyncMock(), {"text": text, "user_id": user, "channel_id": channel}, AsyncMock()
            )
        )
        return "\n".join(said)

    return SimpleNamespace(db=db, settings=settings, run=run)


def test_help_is_short_first_and_role_aware(env):
    from bot.utils.text import MAX_SLACK_TEXT

    short = env.run("help")
    assert len(short) < 1200
    assert "`/nugget help all`" in short
    assert "`admin`" not in short and "`owner`" not in short

    everything = env.run("help all")
    assert "/nugget doctor" not in everything and "/nugget mcp" not in everything
    assert "/nugget pending" in env.run("help all", user="U_MOD")
    admin = env.run("help all", user="U_ADMIN")
    assert "/nugget doctor" in admin and "/nugget mcp" not in admin
    assert "/nugget mcp" in env.run("help all", user="U_OWNER")
    assert len(short) < MAX_SLACK_TEXT


def test_help_topics_accept_the_words_people_use(env):
    assert "/nugget timer" in env.run("help timer")
    assert "/nugget todo done" in env.run("help todo")
    assert "no help topic called `quantum`" in env.run("help quantum")
    # a member can't open the admin page, and isn't told it exists
    assert "no help topic" in env.run("help setup")


def test_members_are_not_told_to_dm_a_bot_that_ignores_dms(env):
    assert "dm me" not in env.run("help")
    assert "dm me" in env.run("help", user="U_OWNER")


def test_unknown_command_suggests_the_close_one(env):
    assert "did you mean `/nugget reminders`?" in env.run("remindrs")
    assert "`/nugget help`" in env.run("zzzzzz")


def test_status_for_members_and_admins(env):
    env.db.add_task("U1", "write tests")
    text = env.run("status")
    assert "ai: on" in text and "1 open task" in text
    assert "@mention me" in text
    assert "setup" not in text
    assert "/nugget doctor" in env.run("status", user="U_ADMIN")


def test_status_is_honest_about_outages_and_quiet_channels(env, monkeypatch):
    monkeypatch.setattr(commands, "primary_status", lambda _db: (True, "daily"))
    monkeypatch.setattr(commands, "fallback_provider", lambda *_a: None)
    env.settings.ai_base_url = "https://ai.hackclub.com/proxy/v1"
    assert "out of budget for today" in env.run("status")
    # the quota record is Hack Club AI's, so it says nothing about another provider
    env.settings.ai_base_url = "https://api.openai.com/v1"
    assert "ai: on" in env.run("status")
    env.settings.ai_allowed.return_value = False
    assert "don't chat in this channel" in env.run("status")


def test_flip_flips_a_coin(env):
    # it shared a handler with /nugget roll and rolled a d20
    assert "flipped a coin" in env.run("flip")


def test_timer_needs_no_label_but_a_reminder_does(env):
    env.run("timer 10m")
    assert env.db.list_reminders("U1")[0]["text"] == "time's up"
    text = env.run("reminder 10m")
    assert "what should i say" in text and "couldn't read the time" not in text
    assert len(env.db.list_reminders("U1")) == 1


def test_bare_todo_reports_a_full_list(env):
    for _ in range(200):
        env.db.add_task("U1", "filler")
    text = env.run("todo buy milk")
    assert "200 pending tasks" in text and "#0" not in text
    assert "...and 170 more" in env.run("todo")


def test_todo_echo_is_escaped(env):
    text = env.run("todo add ping <!channel>")
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text


def test_late_dm_reminders_say_when_they_were_due(env):
    now = datetime.now(timezone.utc)
    late = {"target": "dm:U1", "next_run": (now - timedelta(hours=3)).timestamp()}
    assert "this was due" in scheduler._late_note(late)
    assert scheduler._late_note({**late, "next_run": now.timestamp()}) == ""
    assert scheduler._late_note({**late, "target": "C1"}) == ""


def test_listening_does_not_spend_the_allowance_for_asking(monkeypatch):
    from bot.ai.limits import RateLimiter, gate_retry_after, user_retry_after

    monkeypatch.setattr(runtime, "ai_limiter", RateLimiter(2))
    monkeypatch.setattr(runtime, "ai_global_limiter", RateLimiter(2))
    assert [gate_retry_after("U1") > 0 for _ in range(3)] == [False, False, True]
    assert user_retry_after("U1") == 0


def test_closed_dm_is_explained_once_a_day(env, monkeypatch):
    from bot.features import agent

    post = AsyncMock()
    monkeypatch.setattr(agent, "post", post)
    monkeypatch.setattr(agent, "_closed_dm_notice", {})
    for text in ("leave me alone", "hi", "hello?"):
        asyncio.run(agent._handle_dm({"user": "U1", "channel": "D1", "text": text}, AsyncMock()))
    post.assert_awaited_once()
    assert "@mention me" in post.await_args.args[2]


def test_status_reports_a_personal_mute(env):
    env.db.opt_out("U_OWNER", source="asked")
    said = env.run("status", user="U_OWNER", channel="D1")
    assert "/nugget unmute" in said
    assert "i answer everything" not in said


def test_status_knows_the_control_channel(env):
    env.db.kv_set("config:control_channel_id", "CCONTROL")
    env.settings.ai_allowed.return_value = False
    assert "i answer everything" in env.run("status", user="U_OWNER", channel="CCONTROL")


def test_suggestions_only_name_commands_you_can_run(env):
    assert "/nugget setup" not in env.run("setpu")
    assert "did you mean `/nugget setup`" in env.run("setpu", user="U_ADMIN")


def test_private_access_admins_see_private_commands(env):
    env.settings.private_access.side_effect = lambda user: user == "U_OWNER"
    assert "/nugget huddle" not in env.run("help all", user="U_ADMIN")
    env.settings.private_access.side_effect = lambda user: user in {"U_OWNER", "U_ADMIN"}
    shown = env.run("help all", user="U_ADMIN")
    assert "/nugget huddle" in shown and "/nugget compact" in shown
    assert "/nugget mcp" not in shown


def test_closed_dm_notice_retries_after_a_failed_post(monkeypatch):
    from bot.features import agent as agent_features

    post = AsyncMock(side_effect=[None, {"ts": "1.0"}, {"ts": "2.0"}])
    monkeypatch.setattr(agent_features, "post", post)
    agent_features._closed_dm_notice.pop("U_RETRY", None)
    for _ in range(3):
        asyncio.run(agent_features._explain_closed_dm("D9", "U_RETRY", AsyncMock()))
    assert post.await_count == 2
