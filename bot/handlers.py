from __future__ import annotations

import logging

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
    threads,
    welcomer,
)

logger = logging.getLogger(__name__)


def register(app) -> None:
    app.event("message")(agent.on_message)
    app.event("app_mention")(agent.on_app_mention)
    app.event("reaction_added")(agent.on_reaction_added)
    app.event("reaction_removed")(agent.on_reaction_removed)

    welcomer.register(app)
    access.register(app)
    anchors.register(app)
    approvals.register(app)
    help_feature.register(app)
    home.register(app)
    snippets.register(app)
    polls.register(app)
    threads.register(app)
    ping_police.register(app)
    recaps.register(app)
    setup.register(app)
    router.register(app)
    shortcuts.register(app)
    dm_chats.register(app)

    app.error(_on_error)


async def _on_error(error, body, logger) -> None:
    logger.error("unhandled bolt error: %s", error, exc_info=error)
