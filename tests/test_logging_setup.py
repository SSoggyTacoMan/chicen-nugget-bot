import logging
from types import SimpleNamespace

from bot import logging_setup


def test_setup_logging_is_idempotent_and_writes_a_file(tmp_path, monkeypatch):
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_filters = list(root.filters)
    old_level = root.level
    old_configured = logging_setup._CONFIGURED
    old_levels = {
        name: logging.getLogger(name).level
        for name in ("slack_bolt", "slack_sdk", "httpx", "openai")
    }
    try:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        logging_setup._CONFIGURED = False
        monkeypatch.setattr(
            logging_setup, "settings", SimpleNamespace(log_dir=tmp_path)
        )

        filters_before = len(root.filters)
        logging_setup.setup_logging()
        added = [handler for handler in root.handlers if handler not in old_handlers]
        assert len(added) == 2
        assert logging_setup._CONFIGURED is True
        assert (tmp_path / "bot.log").exists()
        # logger-level filters never run for propagated records, so the
        # secret-redacting backstop must sit on every handler, not the root logger
        assert len(root.filters) == filters_before
        for handler in added:
            assert any(
                isinstance(f, logging_setup._RedactSecretsFilter)
                for f in handler.filters
            )
        logging_setup.setup_logging()
        added_again = [h for h in root.handlers if h not in old_handlers]
        assert len(added_again) == 2
        for handler in added_again:
            assert sum(
                isinstance(f, logging_setup._RedactSecretsFilter)
                for f in handler.filters
            ) == 1

        logging.getLogger("bot.test").info("hello from the test")
        assert "hello from the test" in (tmp_path / "bot.log").read_text(
            encoding="utf-8"
        )
        # a secret logged through a child logger is redacted in the file too
        logging.getLogger("bot.test").warning("leak sk-abcdefgh12345678 here")
        logged = (tmp_path / "bot.log").read_text(encoding="utf-8")
        assert "sk-abcdefgh12345678" not in logged
        assert "[redacted]" in logged
        assert "leak" in logged

        logging_setup.setup_logging()
        assert len([handler for handler in root.handlers if handler not in old_handlers]) == 2
        assert logging.getLogger("slack_bolt").level == logging.WARNING
        assert logging.getLogger("slack_sdk").level == logging.WARNING
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("openai").level == logging.WARNING
    finally:
        for handler in list(root.handlers):
            if handler not in old_handlers:
                root.removeHandler(handler)
                handler.close()
        for handler in old_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        for f in list(root.filters):
            if f not in old_filters:
                root.removeFilter(f)
        root.setLevel(old_level)
        logging_setup._CONFIGURED = old_configured
        for name, level in old_levels.items():
            logging.getLogger(name).setLevel(level)


def test_setup_logging_survives_an_unwritable_log_dir(tmp_path, monkeypatch):
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_configured = logging_setup._CONFIGURED
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    try:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        logging_setup._CONFIGURED = False
        monkeypatch.setattr(
            logging_setup, "settings", SimpleNamespace(log_dir=blocker / "logs")
        )
        logging_setup.setup_logging()
        assert logging_setup._CONFIGURED is True
        assert len(root.handlers) == 1  # console only
    finally:
        for handler in list(root.handlers):
            if handler not in old_handlers:
                root.removeHandler(handler)
                handler.close()
        for handler in old_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        logging_setup._CONFIGURED = old_configured


def test_logging_filter_redacts_exception_tracebacks(tmp_path):
    import logging

    from bot.logging_setup import _RedactSecretsFilter

    try:
        raise RuntimeError("provider said sk-abcdefgh12345678 loudly")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "boom", (), sys.exc_info()
        )
    assert _RedactSecretsFilter().filter(record) is True
    assert "sk-abcdefgh12345678" not in (record.exc_text or "")
    assert "[redacted]" in (record.exc_text or "")
    assert "provider said" in (record.exc_text or "")
