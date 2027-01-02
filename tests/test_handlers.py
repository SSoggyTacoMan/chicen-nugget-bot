
from bot import handlers


class FakeApp:
    def __init__(self):
        self.events = {}
        self.actions = {}
        self.views = {}
        self.commands = {}
        self.error_handler = None

    def event(self, name):
        def register(fn):
            self.events[name] = fn
            return fn

        return register

    def action(self, name):
        def register(fn):
            self.actions[name] = fn
            return fn

        return register

    def view(self, name):
        def register(fn):
            self.views[name] = fn
            return fn

        return register

    def command(self, name):
        def register(fn):
            self.commands[name] = fn
            return fn

        return register

    def shortcut(self, name):
        def register(fn):
            self.commands[name] = fn
            return fn

        return register

    def error(self, fn):
        self.error_handler = fn
        return fn


def test_register_wires_events_actions_views_and_the_error_handler():
    app = FakeApp()
    handlers.register(app)
    assert set(app.events) >= {
        "message",
        "app_mention",
        "reaction_added",
        "reaction_removed",
    }
    assert "access_request" in app.actions
    assert "poll_vote" in app.actions
    assert "send_thread_msg" in app.actions
    assert {
        "spawn_group_join",
        "spawn_group_leave",
        "spawn_shift_leave",
        "spawn_claim_toggle",
        "spawn_form_open",
        "spawn_counter_add",
        "spawn_counter_reset",
        "spawn_raffle_enter",
        "spawn_raffle_draw",
        "spawn_signup_join",
        "spawn_signup_leave",
        "spawn_signup_close",
        "spawn_checkin_toggle",
        "spawn_link_open",
        "spawn_info_open",
        "spawn_invite_join",
        "spawn_reminder_set",
    } <= set(app.actions)
    assert "access_request_modal" in app.views
    assert "access_deny_modal" in app.views
    assert "spawn_form_modal" in app.views
    patterns = {
        key.pattern for key in app.actions if hasattr(key, "pattern")
    }
    assert {
        r"^spawn_role_toggle(?:_|$)",
        r"^spawn_shift_claim(?:_|$)",
    } <= patterns
    assert app.error_handler is handlers._on_error


def test_on_error_logs_the_exception():
    import asyncio
    from unittest.mock import MagicMock

    logger = MagicMock()
    error = RuntimeError("boom")
    asyncio.run(handlers._on_error(error, {"event": "message"}, logger))
    logger.error.assert_called_once()
    assert logger.error.call_args.kwargs["exc_info"] is error


def test_only_one_message_listener_is_registered():
    # Bolt runs only the first matching listener, so a second
    # app.event("message") anywhere would silently never fire.
    registered = []

    class CountingApp(FakeApp):
        def event(self, name):
            registered.append(name)
            return super().event(name)

    handlers.register(CountingApp())
    assert registered.count("message") == 1


def test_on_message_runs_every_listener_and_survives_a_failure(monkeypatch):
    import asyncio

    calls = []

    def listener(name, fail=False):
        async def run(event, client):
            calls.append(name)
            if fail:
                raise RuntimeError(name)

        run.__qualname__ = name
        return run

    monkeypatch.setattr(
        handlers,
        "MESSAGE_LISTENERS",
        (listener("agent", fail=True), listener("snippets"), listener("threads")),
    )
    asyncio.run(handlers.on_message({"type": "message"}, object()))
    assert calls == ["agent", "snippets", "threads"]


def test_on_message_ambient_still_runs_when_thread_continuation_raises(monkeypatch):
    import asyncio
    from unittest.mock import MagicMock

    from bot.features import agent, control as control_channel, mutes, snippets
    from bot.runtime import runtime

    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    monkeypatch.setattr(runtime, "settings", settings)
    monkeypatch.setattr(runtime, "bot_user_id", "U_BOT")
    monkeypatch.setattr(runtime, "user_id", "U_BOI")
    monkeypatch.setattr(runtime, "db", MagicMock())
    monkeypatch.setattr(agent, "is_banned", lambda user_id: False)
    monkeypatch.setattr(snippets, "is_snippet_trigger", lambda text: False)

    async def no(*args, **kwargs):
        return False

    monkeypatch.setattr(agent, "_respect_optout", no)
    monkeypatch.setattr(control_channel, "is_control_channel", lambda channel: False)
    monkeypatch.setattr(mutes, "is_muted", lambda db, channel, thread_ts=None: False)
    monkeypatch.setattr(agent, "_handle_unsubscribe", no)
    monkeypatch.setattr(agent, "_handle_named_mention", no)

    calls = []

    async def boom(event, client):
        calls.append("thread_continuation")
        raise RuntimeError("boom")

    async def ambient(event, client):
        calls.append("ambient")

    monkeypatch.setattr(agent, "_handle_thread_continuation", boom)
    monkeypatch.setattr(agent, "_maybe_ambient", ambient)

    event = {
        "type": "message",
        "channel": "C1",
        "channel_type": "channel",
        "user": "U1",
        "text": "hello there",
        "ts": "1.0",
    }
    asyncio.run(agent.on_message(event, object()))
    assert calls == ["thread_continuation", "ambient"]


def test_message_listeners_cover_every_feature():
    from bot.features import agent, anchors, help as help_feature, ping_police, snippets, threads

    assert set(handlers.MESSAGE_LISTENERS) == {
        agent.on_message,
        snippets.on_snippet_message,
        help_feature.on_help_message,
        anchors.on_anchor_message,
        ping_police.on_message,
        threads.on_message,
    }


def test_bolt_dispatch_reaches_a_feature_listener(monkeypatch):
    """End to end through Bolt: a message reaches more than the first feature."""
    import asyncio
    import json

    from slack_bolt.async_app import AsyncApp
    from slack_bolt.authorization import AuthorizeResult
    from slack_bolt.request.async_request import AsyncBoltRequest

    calls = []

    async def first(event, client):
        calls.append("agent")

    async def second(event, client):
        calls.append("threads")

    monkeypatch.setattr(handlers, "MESSAGE_LISTENERS", (first, second))

    async def authorize(**_kwargs):
        return AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_token="xoxb-test", bot_user_id="UB", bot_id="B1"
        )

    async def run():
        app = AsyncApp(
            signing_secret="test",
            request_verification_enabled=False,
            authorize=authorize,
            ignoring_self_events_enabled=False,
        )
        app.event("message")(handlers.on_message)
        body = {
            "type": "event_callback",
            "team_id": "T1",
            "api_app_id": "A1",
            "event": {"type": "message", "channel": "C1", "user": "U1", "text": "hi", "ts": "1.0"},
        }
        request = AsyncBoltRequest(
            body=json.dumps(body), headers={"content-type": ["application/json"]}
        )
        await app.async_dispatch(request)
        for _ in range(50):
            if len(calls) == 2:
                break
            await asyncio.sleep(0.02)

    asyncio.run(run())
    assert sorted(calls) == ["agent", "threads"]


def test_runtime_locks_are_a_bounded_striped_pool():
    from bot.runtime import _LOCK_STRIPES, runtime

    assert len(runtime.locks) == _LOCK_STRIPES
    # same conversation always gets the same lock
    assert runtime.lock("dm:U1") is runtime.lock("dm:U1")
    # a huge number of distinct conversations never grows the pool
    for i in range(10_000):
        runtime.lock(f"ch:C{i}:{i}")
    assert len(runtime.locks) == _LOCK_STRIPES
