from __future__ import annotations

import logging
import traceback
from logging.handlers import RotatingFileHandler

from bot.config import settings
from bot.utils.text import redact_secrets

_CONFIGURED = False


class _RedactSecretsFilter(logging.Filter):
    """Backstop: no log line may carry a key-shaped token, even by accident."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - logging must never raise
            return True
        record.msg = redact_secrets(message)
        record.args = ()
        if record.exc_info:
            # exc_info is formatted by the handler into a traceback; pre-format
            # it redacted and cache it in exc_text, which the formatter prefers
            try:
                record.exc_text = redact_secrets(
                    "".join(traceback.format_exception(*record.exc_info))
                )
            except Exception:  # noqa: BLE001,S110 - logging must never raise
                pass
        return True


def setup_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s")

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # A logger-level filter never runs for records that propagate up from the
    # module loggers, so the redaction backstop must live on the handlers,
    # which see every record that is actually emitted.
    redact = _RedactSecretsFilter()

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(redact)
    root.addHandler(console)

    try:
        file = RotatingFileHandler(
            settings.log_dir / "bot.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        file.setFormatter(fmt)
        file.addFilter(redact)
        root.addHandler(file)
    except OSError:
        pass  # console-only is fine

    logging.getLogger("slack_bolt").setLevel(logging.WARNING)
    logging.getLogger("slack_sdk").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)
    _CONFIGURED = True
