"""Simple button-based polls with live tallies."""

from __future__ import annotations

import logging
import re
import secrets
from typing import Any

from bot.features.bans import is_banned
from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral, update
from bot.utils.text import escape_mrkdwn, inline_code

logger = logging.getLogger(__name__)

MAX_OPTIONS = 10

__all__ = [
    "bind_poll_channel",
    "cmd_poll",
    "cmd_pollclose",
    "new_poll",
    "poll_message",
    "register",
]


def register(app) -> None:
    # old polls in history used one shared action_id
    app.action("poll_vote")(on_vote)
    app.action(re.compile(r"^poll_vote_"))(on_vote)
    app.action("poll_unvote")(on_unvote)
    app.action("poll_close")(on_close)


def _new_id() -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if not runtime.db.poll(candidate):
            return candidate
    return secrets.token_hex(5)


def _parse_poll(text: str) -> tuple[str, list[str], bool] | None:
    """Parse `/nugget poll` text into (question, options, anonymous).

    A leading `public`/`private`/`anonymous`/`anon` keyword picks the
    visibility; polls are private (voters hidden) unless `public` is given.
    """
    text = text or ""
    anonymous = True
    keyword = re.match(r"\s*(public|private|anonymous|anon)(?=\s)", text, re.IGNORECASE)
    if keyword:
        anonymous = keyword.group(1).lower() != "public"
        text = text[keyword.end() :]
    quoted = [item.strip() for item in re.findall(r'"([^"]+)"', text) if item.strip()]
    if len(quoted) >= 3:
        question, options = quoted[0], quoted[1:]
    else:
        parts = [item.strip() for item in re.split(r"[|\n]+", text or "") if item.strip()]
        if len(parts) < 3:
            return None
        question, options = parts[0], parts[1:]
    options = options[:MAX_OPTIONS]
    if len(options) < 2:
        return None
    return question[:200], [option[:120] for option in options], anonymous


def _bar(count: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    filled = round(width * count / total)
    return "█" * filled + "░" * (width - filled)


MAX_VOTER_MENTIONS = 20
# slack section text is capped at 3000; leave headroom
MAX_SECTION_TEXT = 2800


def _blocks(
    poll: dict[str, Any],
    counts: list[int],
    total: int,
    voters: list[list[str]] | None = None,
) -> list[dict[str, Any]]:
    anonymous = bool(poll.get("anonymous", 1))
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            # question/options are escaped at creation time before storage
            "text": {"type": "mrkdwn", "text": f"*{poll['question']}*"},
        }
    ]
    lines = []
    for idx, option in enumerate(poll["options"]):
        count = counts[idx] if idx < len(counts) else 0
        pct = round(100 * count / total) if total else 0
        line = f"`{_bar(count, total)}` {option}: *{count}* ({pct}%)"
        if not anonymous and voters and idx < len(voters) and voters[idx]:
            names = ", ".join(f"<@{user}>" for user in voters[idx][:MAX_VOTER_MENTIONS])
            extra = len(voters[idx]) - MAX_VOTER_MENTIONS
            line += f"\n{names}" + (f" +{extra} more" if extra > 0 else "")
        lines.append(line)
    # public polls can outgrow one section; keep each under Slack's text limit
    section_text = ""
    for line in lines:
        candidate = f"{section_text}\n{line}" if section_text else line
        if section_text and len(candidate) > MAX_SECTION_TEXT:
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": section_text}}
            )
            section_text = line
        else:
            section_text = candidate
    blocks.append(
        {"type": "section", "text": {"type": "mrkdwn", "text": section_text}}
    )

    if not poll.get("closed"):
        buttons = [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": f"{idx + 1}. {option[:55]}"},
                "action_id": f"poll_vote_{idx}",
                "value": f"{poll['id']}:{idx}",
            }
            for idx, option in enumerate(poll["options"])
        ]
        for start in range(0, len(buttons), 5):
            blocks.append({"type": "actions", "elements": buttons[start : start + 5]})
        close_and_clear = []
        if total:
            close_and_clear.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Clear my vote"},
                    "action_id": "poll_unvote",
                    "value": poll["id"],
                }
            )
        close_and_clear.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Close poll"},
                "action_id": "poll_close",
                "value": poll["id"],
            }
        )
        blocks.append({"type": "actions", "elements": close_and_clear})

    footer = f"`#{poll['id']}` · {'private' if anonymous else 'public'} poll"
    if poll.get("creator"):
        footer += f" by <@{poll['creator']}>"
    footer += f" · {total} vote{'s' if total != 1 else ''}"
    if poll.get("closed"):
        footer += " · poll closed"
    else:
        footer += (
            " · click an option to vote, click another to change it · "
            "creator/admin can press Close poll"
        )
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    return blocks


async def _refresh(client, poll_id: str) -> bool:
    poll = runtime.db.poll(poll_id)
    if not poll or not poll.get("message_ts"):
        return False
    counts, total = runtime.db.poll_counts(poll_id)
    voters = None if poll.get("anonymous", 1) else runtime.db.poll_voters(poll_id)
    return bool(
        await update(
            client,
            poll["channel_id"],
            poll["message_ts"],
            f"poll: {poll['question']}",
            blocks=_blocks(poll, counts, total, voters),
        )
    )


def new_poll(
    question: str, options: list[str], creator: str, anonymous: bool = True
) -> str:
    """Store a new poll with escaped text and return its id."""
    safe_question = escape_mrkdwn(question.strip()[:200])
    safe_options = [escape_mrkdwn(option.strip()[:120]) for option in options][:10]
    poll_id = _new_id()
    runtime.db.create_poll(
        poll_id, "", safe_question, safe_options, creator, anonymous=anonymous
    )
    return poll_id


def poll_message(poll_id: str) -> tuple[str, list[dict[str, Any]]] | None:
    """Return the fallback text and initial Block Kit payload for a poll."""
    poll = runtime.db.poll(poll_id)
    if not poll:
        return None
    return f"poll: {poll['question']}", _blocks(
        poll, [0] * len(poll["options"]), 0
    )


def bind_poll_channel(poll_id: str, channel_id: str, ts: str) -> None:
    runtime.db.bind_poll_message(poll_id, channel_id, ts)


async def cmd_poll(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id")
    channel_id = command.get("channel_id")
    parsed = _parse_poll(command.get("text", ""))
    if not parsed:
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            'usage: `/nugget poll [public|private] "question" "option one" "option two"` '
            '(2-10 options). you can also separate options with `|`. '
            'polls are private by default; `public` shows who voted for what.',
        )
        return
    question, options, anonymous = parsed
    poll_id = new_poll(question, options, user_id, anonymous=anonymous)
    payload = poll_message(poll_id)
    if payload is None:
        return
    text, blocks = payload
    result = await post(client, channel_id, text, blocks=blocks)
    if result:
        bind_poll_channel(poll_id, channel_id, result["ts"])


async def on_vote(ack, body, client) -> None:
    await ack()
    action = (body.get("actions") or [{}])[0]
    user_id = (body.get("user") or {}).get("id")
    if not user_id or is_banned(user_id):
        return
    try:
        poll_id, index_s = (action.get("value") or "").split(":", 1)
        index = int(index_s)
    except (ValueError, AttributeError):
        return
    poll = runtime.db.poll(poll_id)
    if not poll:
        return
    if poll.get("closed"):
        await _ephemeral(body, client, "this poll is closed.")
        return
    if not (0 <= index < len(poll["options"])):
        return
    runtime.db.vote_poll(poll_id, user_id, index)
    await _refresh(client, poll_id)


async def on_unvote(ack, body, client) -> None:
    await ack()
    action = (body.get("actions") or [{}])[0]
    user_id = (body.get("user") or {}).get("id")
    poll_id = action.get("value")
    if not user_id or not poll_id or is_banned(user_id):
        return
    poll = runtime.db.poll(poll_id)
    if not poll or poll.get("closed"):
        return
    runtime.db.unvote_poll(poll_id, user_id)
    await _refresh(client, poll_id)


async def on_close(ack, body, client) -> None:
    await ack()
    action = (body.get("actions") or [{}])[0]
    user_id = (body.get("user") or {}).get("id")
    poll_id = str(action.get("value") or "").strip()
    if not user_id or not poll_id or is_banned(user_id):
        return
    poll = runtime.db.poll(poll_id)
    if not poll:
        return
    settings = runtime.settings
    try:
        is_admin = bool(settings.is_admin(user_id))
    except Exception:  # noqa: BLE001 - mock settings in tests
        is_admin = False
    if poll["creator"] != user_id and not (
        user_id == getattr(settings, "owner_user_id", "") or is_admin
    ):
        await _ephemeral(body, client, "only the poll creator or an admin can close it.")
        return
    if poll.get("closed"):
        refreshed = await _refresh(client, poll_id)
        await _ephemeral(
            body,
            client,
            "this poll is already closed. "
            + ("refreshed the card." if refreshed else "couldn't refresh the card."),
        )
        return
    runtime.db.close_poll(poll_id)
    refreshed = await _refresh(client, poll_id)
    await _ephemeral(
        body,
        client,
        "closed this poll."
        if refreshed
        else "closed this poll, but i couldn't refresh the card.",
    )


async def cmd_pollclose(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id")
    channel_id = command.get("channel_id")
    poll_id = (command.get("text") or "").strip().lstrip("#")
    if not poll_id:
        await post_ephemeral(client, channel_id, user_id, "usage: `/nugget pollclose <poll-id>`")
        return
    poll = runtime.db.poll(poll_id)
    if not poll:
        await post_ephemeral(client, channel_id, user_id, f"no poll `{inline_code(poll_id)}`.")
        return
    if poll["creator"] != user_id and not runtime.settings.is_admin(user_id):
        await post_ephemeral(client, channel_id, user_id, "only the poll creator or an admin can close it.")
        return
    runtime.db.close_poll(poll_id)
    await _refresh(client, poll_id)
    await post_ephemeral(client, channel_id, user_id, f"closed poll `{inline_code(poll_id)}`.")


async def _ephemeral(body: dict[str, Any], client, text: str) -> None:
    channel = (body.get("container") or {}).get("channel_id") or (body.get("channel") or {}).get("id")
    user_id = (body.get("user") or {}).get("id")
    if channel and user_id:
        await post_ephemeral(client, channel, user_id, text)
