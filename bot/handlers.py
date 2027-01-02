from __future__ import annotations

import asyncio
import logging
from typing import Any

from bot.features import (
    access,
    agent,
    anchors,
    approvals,
    dm_chats,
    help as help_feature,
    home,
    ping_police,
    polls,
    recaps,
    router,
    setup,
    shortcuts,
    snippets,
    spawn,
    threads,
    welcomer,
)

logger = logging.getLogger(__name__)


# Bolt runs only the first listener that matches an event and then stops, so
# a second app.event("message") never fires. Every feature that reacts to
# channel messages is listed here instead, and one listener fans out to them.
MESSAGE_LISTENERS = (
    agent.on_message,
    snippets.on_snippet_message,
    help_feature.on_help_message,
    anchors.on_anchor_message,
    ping_police.on_message,
    threads.on_message,
)


async def on_message(event: dict[str, Any], client) -> None:
    # Run side by side: an AI turn in agent.on_message can take a while, and a
    # snippet or anchor repost shouldn't wait for it. One failing listener
    # doesn't stop the others.
    results = await asyncio.gather(
        *(listener(event, client) for listener in MESSAGE_LISTENERS),
        return_exceptions=True,
    )
    for listener, result in zip(MESSAGE_LISTENERS, results):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            logger.error(
                "message listener %s failed: %s",
                getattr(listener, "__qualname__", listener),
                result,
                exc_info=result,
            )


def register(app) -> None:
    app.event("message")(on_message)
    app.event("app_mention")(agent.on_app_mention)
    app.event("reaction_added")(agent.on_reaction_added)
    app.event("reaction_removed")(agent.on_reaction_removed)

    welcomer.register(app)
    spawn.register(app)
    access.register(app)
    anchors.register(app)
    approvals.register(app)
    help_feature.register(app)
    home.register(app)
    snippets.register(app)
    polls.register(app)
    threads.register(app)
    recaps.register(app)
    setup.register(app)
    router.register(app)
    shortcuts.register(app)
    dm_chats.register(app)

    app.error(_on_error)


async def _on_error(error, body, logger) -> None:
    logger.error("unhandled bolt error: %s", error, exc_info=error)
