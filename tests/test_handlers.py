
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
    assert "access_request_modal" in app.views
    assert "access_deny_modal" in app.views
    assert app.error_handler is handlers._on_error


def test_on_error_logs_the_exception():
    import asyncio
    from unittest.mock import MagicMock

    logger = MagicMock()
    error = RuntimeError("boom")
    asyncio.run(handlers._on_error(error, {"event": "message"}, logger))
    logger.error.assert_called_once()
    assert logger.error.call_args.kwargs["exc_info"] is error
