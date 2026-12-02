"""``/nugget game``: tic-tac-toe and Connect 4 in the owner's DM."""

from __future__ import annotations

import logging

from bot import games
from bot.runtime import runtime
from bot.slack_api import post_ephemeral

logger = logging.getLogger(__name__)


async def cmd_game(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != runtime.settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can play.")
        return
    if not channel_id.startswith("D"):
        await post_ephemeral(client, channel_id, user_id, "games are DM-only.")
        return
    text = (command.get("text") or "").strip()
    head, _, rest = text.partition(" ")
    head = head.lower() or "status"
    if head in games.GAMES:
        result = games.new_game(user_id, head)
    elif head == "new":
        result = games.new_game(user_id, rest.strip() or "tictactoe")
    elif head in {"move", "play"}:
        try:
            result = games.move(user_id, int(rest.strip().split()[0]))
        except (IndexError, ValueError):
            result = "use `/nugget game move <number>`."
    elif head in {"quit", "end", "stop"}:
        result = games.quit_game(user_id)
    else:
        result = games.status(user_id)
    await post_ephemeral(client, channel_id, user_id, result)


__all__ = ["cmd_game"]
