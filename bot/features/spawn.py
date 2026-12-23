"""Interactive messages spawned from chat by the agent.

Each ``spawn_*`` tool posts a message with buttons in a channel. The button
handlers live here so anyone who clicks gets their own ephemeral reply while
the original message stays usable for everyone else.
"""

from __future__ import annotations

import json
import logging
import random
import re
import secrets
import time
from datetime import datetime
from typing import Any

from bot.boi_delivery import post_as_boi
from bot.features.bans import is_banned
from bot.reminders import confirmation_text, create_reminder, dm_target
from bot.runtime import runtime
from bot.slack_api import (
    all_usergroups,
    ensure_public_member,
    ensure_usergroup_member,
    ensure_usergroup_not_member,
    error_code,
    invite_to_channel,
    is_channel_member,
    post,
    post_ephemeral,
    toggle_usergroup_member,
    update,
    web_usergroups,
)
from bot.utils.text import (
    disarm_broadcasts,
    disarm_mentions,
    escape_mrkdwn,
    format_mrkdwn,
)
from bot.utils.timeparse import parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

GROUP_JOIN_ACTION = "spawn_group_join"
GROUP_LEAVE_ACTION = "spawn_group_leave"
SIGNUP_JOIN_ACTION = "spawn_signup_join"
SIGNUP_LEAVE_ACTION = "spawn_signup_leave"
SIGNUP_CLOSE_ACTION = "spawn_signup_close"
CHECKIN_ACTION = "spawn_checkin_toggle"
LINK_ACTION = "spawn_link_open"
INFO_ACTION = "spawn_info_open"
INVITE_ACTION = "spawn_invite_join"
REMINDER_ACTION = "spawn_reminder_set"
ROLE_TOGGLE_ACTION = "spawn_role_toggle"
SHIFT_CLAIM_ACTION = "spawn_shift_claim"
SHIFT_LEAVE_ACTION = "spawn_shift_leave"
CLAIM_TOGGLE_ACTION = "spawn_claim_toggle"
FORM_OPEN_ACTION = "spawn_form_open"
FORM_MODAL_CALLBACK = "spawn_form_modal"
COUNTER_ADD_ACTION = "spawn_counter_add"
COUNTER_RESET_ACTION = "spawn_counter_reset"
RAFFLE_ENTER_ACTION = "spawn_raffle_enter"
RAFFLE_DRAW_ACTION = "spawn_raffle_draw"


def register(app) -> None:
    app.action(GROUP_JOIN_ACTION)(on_group_join)
    app.action(GROUP_LEAVE_ACTION)(on_group_leave)
    app.action(re.compile(r"^spawn_role_toggle(?:_|$)"))(on_role_toggle)
    app.action(re.compile(r"^spawn_shift_claim(?:_|$)"))(on_shift_claim)
    app.action(SHIFT_LEAVE_ACTION)(on_shift_leave)
    app.action(CLAIM_TOGGLE_ACTION)(on_claim_toggle)
    app.action(FORM_OPEN_ACTION)(on_form_open)
    app.view(FORM_MODAL_CALLBACK)(on_form_submit)
    app.action(COUNTER_ADD_ACTION)(on_counter_add)
    app.action(COUNTER_RESET_ACTION)(on_counter_reset)
    app.action(RAFFLE_ENTER_ACTION)(on_raffle_enter)
    app.action(RAFFLE_DRAW_ACTION)(on_raffle_draw)
    app.action(SIGNUP_JOIN_ACTION)(on_signup_join)
    app.action(SIGNUP_LEAVE_ACTION)(on_signup_leave)
    app.action(SIGNUP_CLOSE_ACTION)(on_signup_close)
    app.action(CHECKIN_ACTION)(on_checkin_toggle)
    app.action(LINK_ACTION)(on_link_ack)
    app.action(INFO_ACTION)(on_info_open)
    app.action(INVITE_ACTION)(on_invite_join)
    app.action(REMINDER_ACTION)(on_reminder_set)


# ----------------------------------------------------------- group resolution
def _group_needle(query: str) -> str:
    text = (query or "").strip()
    # Slack renders usergroup mentions as <!subteam^S123|@handle> or
    # <@subteam^S123>; pull out the id, then fall back to @handle/name.
    match = re.search(r"subteam\^([A-Z0-9]+)", text, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    return text.strip("<>").lstrip("@").strip()


def match_usergroup(
    groups: list[dict[str, Any]], query: str, *, exact: bool = False
) -> dict[str, Any] | None:
    """Find a usergroup by id, @handle, name, or a unique substring."""
    needle = _group_needle(query).lower()
    if not needle:
        return None
    for group in groups:
        if str(group.get("id") or "").lower() == needle:
            return group
    for group in groups:
        handle = str(group.get("handle") or "").lstrip("@").lower()
        name = str(group.get("name") or "").strip().lstrip("@").lower()
        if needle in {handle, name}:
            return group
    if exact:
        return None
    matches = [
        group
        for group in groups
        if needle
        in " ".join(
            str(group.get(key) or "")
            for key in ("id", "handle", "name", "description")
        ).lower()
    ]
    return matches[0] if len(matches) == 1 else None


async def resolve_ping_group(
    client,
    query: str,
    *,
    default_id: str | None = None,
    include_disabled: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve a ping group name/id to its Slack usergroup record."""
    raw = (query or "").strip()
    groups = await all_usergroups(client, include_disabled=include_disabled)
    if groups is None:
        return None, (
            "couldn't list ping groups: the user token needs the "
            "`usergroups:read` scope (reinstall the app from the manifest)."
        )
    if not raw:
        if default_id:
            for group in groups:
                if str(group.get("id") or "") == default_id:
                    return group, ""
            return {"id": default_id, "handle": "", "name": default_id}, ""
        if len(groups) == 1:
            return groups[0], ""
        if not groups:
            return None, "this workspace has no ping groups yet. create one first."
        names = ", ".join(
            "@" + str(group.get("handle") or group.get("id")) for group in groups[:12]
        )
        return None, f"which ping group? available: {names}"
    group = match_usergroup(groups, raw)
    if group is None and not groups:
        found = await web_usergroups(
            client, _group_needle(raw), include_disabled=include_disabled
        )
        # web results are capped, so a unique substring there proves nothing.
        group = match_usergroup(found, raw, exact=True)
    if group is None:
        return None, f"could not find a ping group matching {raw!r}."
    return group, ""


def group_label(group: dict[str, Any]) -> str:
    handle = str(group.get("handle") or "").strip()
    if handle:
        return "@" + handle.lstrip("@")
    return str(group.get("name") or group.get("id") or "ping group")


# ----------------------------------------------------------------- link buttons
def link_button_blocks(label: str, url: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": (label.strip() or "open link")[:75],
                        "emoji": True,
                    },
                    "url": url,
                    "action_id": LINK_ACTION,
                }
            ],
        }
    ]


async def on_link_ack(ack) -> None:
    await ack()


# ----------------------------------------------------------------- info buttons
def new_info_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(4)
        if db.info_button(candidate) is None:
            return candidate
    return secrets.token_hex(6)


def create_info_button(
    db,
    *,
    body: str = "",
    snippet_name: str = "",
    created_by: str = "",
) -> str:
    info_id = new_info_id(db)
    db.create_info_button(info_id, body, snippet_name, created_by)
    return info_id


def info_button_blocks(info_id: str, label: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": (label.strip() or "open info")[:75],
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": INFO_ACTION,
                    "value": info_id,
                }
            ],
        }
    ]


async def on_info_open(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    channel = (
        (body.get("container") or {}).get("channel_id")
        or (body.get("channel") or {}).get("id")
        or ""
    )
    info_id = str(action.get("value") or "").strip()
    if not user_id or not info_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.info_button(info_id)
    if row is None:
        await _reply(body, respond, client, "that info button is no longer available.")
        return
    raw_body = str(row.get("body") or "")
    if not raw_body.strip():
        await _reply(body, respond, client, "nothing is attached to that button yet.")
        return
    # Neutralize mentions in stored text like snippet replies do, then expand
    # the intentional user/channel placeholders.
    text = disarm_mentions(disarm_broadcasts(format_mrkdwn(raw_body)))
    text = text.replace("{user}", f"<@{user_id}>")
    if channel:
        text = text.replace("{channel}", f"<#{channel}>")
    if not await post_as_boi(client, user_id, text):
        await _reply(body, respond, client, text)
        return
    await _reply(body, respond, client, "sent it to your DMs.")


# ------------------------------------------------------------- reminder buttons
def new_reminder_button_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(4)
        if db.reminder_button(candidate) is None:
            return candidate
    return secrets.token_hex(6)


def create_reminder_button(
    db,
    *,
    when_text: str,
    reminder_text: str,
    created_by: str = "",
) -> str:
    button_id = new_reminder_button_id(db)
    db.create_reminder_button(
        button_id, when_text, reminder_text, created_by
    )
    return button_id


def reminder_button_blocks(button_id: str, label: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": (label.strip() or "remind me")[:75],
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": REMINDER_ACTION,
                    "value": button_id,
                }
            ],
        }
    ]


async def on_reminder_set(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    button_id = str(action.get("value") or "").strip()
    if not user_id or not button_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.reminder_button(button_id)
    if row is None:
        await _reply(body, respond, client, "that reminder button is no longer available.")
        return
    tz = tzinfo()
    parsed = parse_when(
        str(row.get("when_text") or ""), tz=tz, require_rest=False
    )
    if parsed is None:
        await _reply(
            body, respond, client, "that reminder timing isn't valid anymore."
        )
        return
    target = dm_target(user_id)
    reminder = create_reminder(
        runtime.db,
        runtime.settings,
        user_id=user_id,
        target=target,
        parsed=parsed,
        text=str(row.get("reminder_text") or ""),
        tz=tz,
    )
    if reminder is None:
        await _reply(
            body,
            respond,
            client,
            "you already have too many active reminders. remove one first.",
        )
        return
    await _reply(
        body, respond, client, confirmation_text(reminder, tz, target)
    )


# --------------------------------------------------------------- invite buttons
def invite_button_blocks(label: str, channel_id: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": (label.strip() or "join channel")[:75],
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": INVITE_ACTION,
                    "value": channel_id,
                }
            ],
        }
    ]


async def on_invite_join(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    channel_id = str(action.get("value") or "").strip()
    if not user_id or not channel_id:
        return
    if is_banned(user_id):
        return
    if user_id in {runtime.bot_user_id, runtime.user_id}:
        return
    actors = []
    for actor in (runtime.user_client, runtime.client, client):
        if actor is not None and actor not in actors:
            actors.append(actor)
    if not actors:
        await _reply(
            body, respond, client, "i can't add people to channels right now."
        )
        return
    last_error: str | None = None
    saw_missing_scope = False
    for actor in actors:
        already = await is_channel_member(actor, channel_id, user_id)
        if already is True:
            await _reply(
                body, respond, client, f"you're already in <#{channel_id}>."
            )
            return
        ok, err = await invite_to_channel(actor, channel_id, user_id)
        if not ok and err == "not_in_channel":
            token = getattr(actor, "token", "")
            if isinstance(token, str) and token.startswith("xoxb-"):
                status = await ensure_public_member(actor, channel_id)
                if status in {"joined", "member"}:
                    ok, err = await invite_to_channel(actor, channel_id, user_id)
        if ok:
            await _reply(body, respond, client, f"added you to <#{channel_id}>.")
            return
        last_error = err
        if err == "missing_scope":
            saw_missing_scope = True
        # The user session might not be in the channel (or can't invite
        # itself); try the next available identity before giving up.
        continue
    if last_error in {"not_in_channel", "channel_not_found"}:
        text = f"couldn't add you to <#{channel_id}>: i can't access that channel."
    elif last_error == "missing_scope" or saw_missing_scope:
        text = (
            f"couldn't add you to <#{channel_id}>: the account needs the "
            "`channels:write.invites`/`groups:write.invites` scope."
        )
    elif last_error in {"cant_invite_self", "user_is_restricted"}:
        text = f"couldn't add you to <#{channel_id}>: slack won't let me invite you."
    else:
        text = (
            f"couldn't add you to <#{channel_id}>: "
            f"{escape_mrkdwn(str(last_error or 'unknown error'))}."
        )
    await _reply(body, respond, client, text)


# -------------------------------------------------------------- role picker
def role_picker_blocks(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buttons = []
    for index, group in enumerate(groups[:10]):
        group_id = str(group.get("id") or "")
        label = group_label(group)
        buttons.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f":bell: {label}"[:75],
                    "emoji": True,
                },
                "action_id": f"{ROLE_TOGGLE_ACTION}_{index}",
                "value": group_id,
            }
        )
    return [
        {"type": "actions", "elements": buttons[start : start + 5]}
        for start in range(0, len(buttons), 5)
    ]


async def on_role_toggle(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    group_id = str(action.get("value") or "").strip()
    if not user_id or not group_id:
        return
    if is_banned(user_id):
        return
    if runtime.user_client is None:
        await _reply(body, respond, client, group_join_text("failed"))
        return
    result = await toggle_usergroup_member(runtime.user_client, group_id, user_id)
    if result == "removed":
        text = group_leave_text("removed")
    elif result in {"failed_empty", "failed_remove"}:
        text = group_leave_text(result)
    elif result == "failed_add":
        text = group_join_text("failed")
    else:
        text = group_join_text(result)
    await _reply(body, respond, client, text)


# --------------------------------------------------------------- group buttons
def group_button_blocks(
    group_id: str,
    *,
    mode: str = "join",
    label: str = "",
) -> list[dict[str, Any]]:
    """Action block for join/leave/panel user-group buttons."""
    elements: list[dict[str, Any]] = []
    suffix = f" {label}" if label else ""
    if mode in {"join", "panel"}:
        elements.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f":bell: join{suffix}"[:75],
                    "emoji": True,
                },
                "style": "primary",
                "action_id": GROUP_JOIN_ACTION,
                "value": group_id,
            }
        )
    if mode in {"leave", "panel"}:
        elements.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f":wave: leave{suffix}"[:75],
                    "emoji": True,
                },
                "action_id": GROUP_LEAVE_ACTION,
                "value": group_id,
            }
        )
    return [{"type": "actions", "elements": elements}]


async def _reply(
    body: dict[str, Any] | None,
    respond,
    client,
    text: str,
) -> None:
    """Send a clicker-only response without touching the original message."""
    if respond is not None:
        try:
            await respond(text=text, replace_original=False)
            return
        except Exception:  # noqa: BLE001 - fall back to an ephemeral post
            logger.debug("respond failed for a spawned button", exc_info=True)
    body = body or {}
    channel = (body.get("container") or {}).get("channel_id") or (
        body.get("channel") or {}
    ).get("id")
    user_id = (body.get("user") or {}).get("id")
    if channel and user_id and client is not None:
        await post_ephemeral(client, channel, user_id, text)


def group_join_text(result: str) -> str:
    if result == "added":
        return ":bell: you're in the ping group."
    if result == "already":
        return ":bell: you're already in the ping group."
    return (
        "couldn't add you to the ping group: my user token may be missing the "
        "`usergroups:write` scope."
    )


def group_leave_text(result: str) -> str:
    if result == "removed":
        return ":wave: removed you from the ping group."
    if result == "not_member":
        return "you weren't in the ping group anyway."
    if result == "failed_empty":
        return (
            "couldn't leave: Slack won't let me remove the last member of the "
            "ping group."
        )
    return (
        "couldn't remove you from the ping group: check my `usergroups:write` "
        "scope, or Slack refused to leave the group empty."
    )


async def on_group_join(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    group = str(action.get("value") or "").strip()
    if not user_id or not group:
        return
    if is_banned(user_id):
        return
    if runtime.user_client is None:
        await _reply(body, respond, client, group_join_text("failed"))
        return
    result = await ensure_usergroup_member(runtime.user_client, group, user_id)
    await _reply(body, respond, client, group_join_text(result))


async def on_group_leave(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    group = str(action.get("value") or "").strip()
    if not user_id or not group:
        return
    if is_banned(user_id):
        return
    if runtime.user_client is None:
        await _reply(body, respond, client, group_leave_text("failed"))
        return
    result = await ensure_usergroup_not_member(runtime.user_client, group, user_id)
    await _reply(body, respond, client, group_leave_text(result))


# --------------------------------------------------------------------- raffles
def new_raffle_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.raffle(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_raffle(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    created_by: str = "",
) -> str:
    raffle_id = new_raffle_id(db)
    db.create_raffle(raffle_id, channel_id, title, description, created_by)
    return raffle_id


def raffle_blocks(row: dict[str, Any], entries: list[str]) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "raffle"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    winner = str(row.get("winner") or "").strip()
    if entries:
        shown = ", ".join(f"<@{user_id}>" for user_id in entries[:40])
        if len(entries) > 40:
            shown += f" and {len(entries) - 40} more"
        roster = f"*{len(entries)} entr{'ies' if len(entries) != 1 else 'y'}*\n{shown}"
    else:
        roster = "*0 entries*\nno one has entered yet."
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": roster[:2900]}},
    ]
    if winner:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f":tada: *Winner: <@{winner}>*",
                },
            }
        )
    else:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": ":ticket: enter / leave",
                            "emoji": True,
                        },
                        "style": "primary",
                        "action_id": RAFFLE_ENTER_ACTION,
                        "value": str(row["id"]),
                    },
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": ":tada: pick winner",
                            "emoji": True,
                        },
                        "action_id": RAFFLE_DRAW_ACTION,
                        "value": str(row["id"]),
                    },
                ],
            }
        )
    return blocks


def raffle_message(db, raffle_id: str) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.raffle(raffle_id)
    if row is None:
        return None
    text = f"raffle: {escape_mrkdwn(str(row.get('title') or raffle_id))}"
    return text, raffle_blocks(row, db.raffle_entries(raffle_id))


async def _refresh_raffle_for(client, body, raffle_id: str) -> bool:
    db = runtime.db
    if db is None:
        return False
    row = db.raffle(raffle_id)
    if row is None:
        return False
    channel = ((body or {}).get("channel") or {}).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is not None and channel and ts:
        try:
            return bool(
                await update(
                    client,
                    str(channel),
                    str(ts),
                    f"raffle: {escape_mrkdwn(str(row.get('title') or ''))}",
                    blocks=raffle_blocks(row, db.raffle_entries(raffle_id)),
                )
            )
        except Exception:  # noqa: BLE001
            return False
    return False


def _is_creator_or_admin(row: dict[str, Any], user_id: str) -> bool:
    if row.get("created_by") == user_id:
        return True
    settings = runtime.settings
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    try:
        return bool(settings.is_admin(user_id))
    except Exception:  # noqa: BLE001 - mock settings in tests
        return False


async def on_raffle_enter(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    raffle_id = str(action.get("value") or "").strip()
    if not user_id or not raffle_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.raffle(raffle_id)
    if row is None:
        await _reply(body, respond, client, "that raffle is no longer available.")
        return
    result = runtime.db.toggle_raffle_entry(raffle_id, user_id)
    title = escape_mrkdwn(str(row.get("title") or "the raffle"))
    if result == "entered":
        await _refresh_raffle_for(client, body, raffle_id)
        await _reply(body, respond, client, f"you entered *{title}*!")
    elif result == "left":
        await _refresh_raffle_for(client, body, raffle_id)
        await _reply(body, respond, client, f"you left *{title}*.")
    elif result == "drawn":
        await _reply(body, respond, client, "this raffle has already been drawn.")
    else:
        await _reply(body, respond, client, "that raffle is no longer available.")


async def on_raffle_draw(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    raffle_id = str(action.get("value") or "").strip()
    if not user_id or not raffle_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.raffle(raffle_id)
    if row is None:
        await _reply(body, respond, client, "that raffle is no longer available.")
        return
    if row.get("winner"):
        if not _is_creator_or_admin(row, user_id):
            await _reply(
                body, respond, client, f"winner already picked: <@{row['winner']}>."
            )
            return
        refreshed = await _refresh_raffle_for(client, body, raffle_id)
        suffix = "" if refreshed else " (card refresh failed; try again)"
        await _reply(
            body,
            respond,
            client,
            f"winner already picked: <@{row['winner']}>.{suffix}",
        )
        return
    if not _is_creator_or_admin(row, user_id):
        await _reply(
            body, respond, client, "only the raffle creator or an admin can pick the winner."
        )
        return
    entries = runtime.db.raffle_entries(raffle_id)
    if not entries:
        await _reply(body, respond, client, "no one has entered the raffle yet.")
        return
    winner = random.choice(entries)
    if not runtime.db.set_raffle_winner(raffle_id, winner):
        await _reply(body, respond, client, "this raffle has already been drawn.")
        return
    refreshed = await _refresh_raffle_for(client, body, raffle_id)
    suffix = (
        ""
        if refreshed
        else " (card refresh failed; press pick winner again to retry)"
    )
    await _reply(
        body,
        respond,
        client,
        f":tada: picked <@{winner}> as the winner!{suffix}",
    )


# --------------------------------------------------------------- live counters
def new_counter_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.counter(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_counter(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    goal: int | None = None,
    created_by: str = "",
) -> str:
    counter_id = new_counter_id(db)
    db.create_counter(
        counter_id, channel_id, title, description, goal, created_by
    )
    return counter_id


def _counter_bar(count: int, goal: int, width: int = 10) -> str:
    if goal <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * count / goal)))
    return "█" * filled + "░" * (width - filled)


def counter_blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "counter"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    count = int(row.get("count") or 0)
    goal = row.get("goal")
    if goal:
        progress = (
            f"`{_counter_bar(count, int(goal))}` *{count}* / {int(goal)}"
        )
    else:
        progress = f"*{count}* press{'es' if count != 1 else ''}"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": progress}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": str(row.get("label") or "count +1")[:75],
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": COUNTER_ADD_ACTION,
                    "value": str(row["id"]),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "reset"},
                    "action_id": COUNTER_RESET_ACTION,
                    "value": str(row["id"]),
                },
            ],
        },
    ]


def counter_message(db, counter_id: str) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.counter(counter_id)
    if row is None:
        return None
    text = f"counter: {escape_mrkdwn(str(row.get('title') or counter_id))}"
    return text, counter_blocks(row)


async def _refresh_counter_for(client, body, counter_id: str) -> None:
    db = runtime.db
    if db is None:
        return
    row = db.counter(counter_id)
    if row is None:
        return
    channel = ((body or {}).get("channel") or {}).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is not None and channel and ts:
        await update(
            client,
            str(channel),
            str(ts),
            f"counter: {escape_mrkdwn(str(row.get('title') or ''))}",
            blocks=counter_blocks(row),
        )


async def on_counter_add(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    counter_id = str(action.get("value") or "").strip()
    if not user_id or not counter_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    count = runtime.db.increment_counter(counter_id)
    if count is None:
        await _reply(body, respond, client, "that counter is no longer available.")
        return
    await _refresh_counter_for(client, body, counter_id)
    await _reply(body, respond, client, f"counted - *{count}* total.")


async def on_counter_reset(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    counter_id = str(action.get("value") or "").strip()
    if not user_id or not counter_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.counter(counter_id)
    if row is None:
        await _reply(body, respond, client, "that counter is no longer available.")
        return
    settings = runtime.settings
    try:
        is_admin = bool(settings.is_admin(user_id))
    except Exception:  # noqa: BLE001 - mock settings in tests
        is_admin = False
    is_staff = user_id == getattr(settings, "owner_user_id", "") or is_admin
    if row.get("created_by") != user_id and not is_staff:
        await _reply(
            body, respond, client, "only the counter creator or an admin can reset it."
        )
        return
    runtime.db.reset_counter(counter_id)
    await _refresh_counter_for(client, body, counter_id)
    await _reply(body, respond, client, "reset the counter to 0.")


# --------------------------------------------------------------- modal forms
def new_form_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(4)
        if db.form(candidate) is None:
            return candidate
    return secrets.token_hex(6)


def create_form(db, **kwargs: Any) -> str:
    form_id = new_form_id(db)
    db.create_form(form_id, **kwargs)
    return form_id


def _form_fields(row: dict[str, Any]) -> list[dict[str, Any]]:
    raw = row.get("fields_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, list):
        return []
    fields: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        fields.append(
            {
                "label": str(item.get("label") or "Answer")[:200],
                "type": "long" if item.get("type") == "long" else "short",
                "required": bool(item.get("required", True)),
                "placeholder": str(item.get("placeholder") or "")[:150],
            }
        )
    return fields


def form_message(db, form_id: str) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.form(form_id)
    if row is None:
        return None
    label = str(row.get("button_label") or "open form")
    message_text = str(row.get("message_text") or "").strip()
    blocks: list[dict[str, Any]] = []
    if message_text:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": message_text[:2900]}}
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": label[:75],
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": FORM_OPEN_ACTION,
                    "value": str(row["id"]),
                }
            ],
        }
    )
    fallback = message_text or escape_mrkdwn(label)
    return fallback, blocks


def form_modal_view(row: dict[str, Any]) -> dict[str, Any]:
    fields = _form_fields(row)
    blocks: list[dict[str, Any]] = []
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    if description:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": description[:2900]}}
        )
    for index, field in enumerate(fields):
        element: dict[str, Any] = {
            "type": "plain_text_input",
            "action_id": "value",
            "multiline": field["type"] == "long",
            "max_length": 300,
        }
        if field.get("placeholder"):
            element["placeholder"] = {
                "type": "plain_text",
                "text": str(field["placeholder"])[:150],
            }
        block: dict[str, Any] = {
            "type": "input",
            "block_id": f"f{index}",
            "label": {"type": "plain_text", "text": str(field["label"])[:200]},
            "element": element,
        }
        if not field.get("required", True):
            block["optional"] = True
        blocks.append(block)
    if not blocks:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "submit this form."},
            }
        )
    title = str(row.get("title") or "form").strip() or "form"
    if len(title) > 24:
        title = title[:23] + "…"
    return {
        "type": "modal",
        "callback_id": FORM_MODAL_CALLBACK,
        "title": {"type": "plain_text", "text": title},
        "submit": {"type": "plain_text", "text": "Submit"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "private_metadata": json.dumps({"form_id": str(row["id"])}),
        "blocks": blocks,
    }


async def on_form_open(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    form_id = str(action.get("value") or "").strip()
    if not user_id or not form_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.form(form_id)
    if row is None:
        await _reply(body, respond, client, "that form is no longer available.")
        return
    trigger_id = body.get("trigger_id")
    if not trigger_id:
        return
    try:
        await client.views_open(
            trigger_id=trigger_id, view=form_modal_view(row)
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("views_open failed for spawned form: %s", error_code(exc))


def _form_response_blocks(
    row: dict[str, Any], answers: list[dict[str, Any]], user_id: str
) -> tuple[str, list[dict[str, Any]]]:
    title = escape_mrkdwn(str(row.get("title") or "form"))
    anonymous = bool(row.get("anonymous"))
    header = f"new response: *{title}*"
    if not anonymous and user_id:
        header += f" from <@{user_id}>"
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header[:2900]}}
    ]
    for answer in answers:
        raw_label = str(answer.get("label") or "Answer")[:200]
        raw_value = str(answer.get("value") or "")
        label = escape_mrkdwn(raw_label)
        if not raw_value:
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*{label}*\n_empty_"},
                }
            )
            continue
        escaped = escape_mrkdwn(raw_value)
        block_text = f"*{label}*\n{escaped}"
        if len(block_text) <= 2900:
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": block_text}}
            )
            continue
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{label}*"}}
        )
        # split the raw value first, then escape, so entities never get cut
        for start in range(0, len(raw_value), 500):
            chunk = escape_mrkdwn(raw_value[start : start + 500])
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": chunk}}
            )
    return header, blocks


async def on_form_submit(ack, body, view, client) -> None:
    raw_meta = str((view or {}).get("private_metadata") or "")
    try:
        meta = json.loads(raw_meta or "{}")
    except (TypeError, ValueError):
        meta = {}
    form_id = str(meta.get("form_id") or "") if isinstance(meta, dict) else ""
    user_id = str((body or {}).get("user", {}).get("id") or "")
    db = runtime.db
    if db is None or not form_id or not user_id:
        await ack()
        return
    row = db.form(form_id)
    if row is None:
        await ack()
        return
    if is_banned(user_id):
        await ack()
        return
    fields = _form_fields(row)
    values = ((view or {}).get("state") or {}).get("values") or {}
    answers: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for index, field in enumerate(fields):
        entered = (
            ((values.get(f"f{index}") or {}).get("value") or {}).get("value")
            or ""
        )
        text = str(entered).strip()
        if field.get("required", True) and not text:
            errors[f"f{index}"] = "This field is required."
        answers.append({"label": field["label"], "value": text})
    if errors:
        await ack(response_action="errors", errors=errors)
        return
    if db.form_submission_count(form_id) >= 1000:
        await ack()
        await post_ephemeral(
            client,
            str(row.get("channel_id") or "") or user_id,
            user_id,
            "this form isn't accepting more responses right now.",
        )
        return
    if db.recent_form_submission_count(form_id, seconds=60) >= 10:
        await ack()
        await post_ephemeral(
            client,
            str(row.get("channel_id") or "") or user_id,
            user_id,
            "too many responses in the last minute - try again shortly.",
        )
        return
    await ack()
    anonymous = bool(row.get("anonymous"))
    stored_user = "" if anonymous else user_id
    header, blocks = _form_response_blocks(row, answers, stored_user)
    destination = str(row.get("destination_channel_id") or row.get("channel_id") or "")
    delivered = False
    if destination:
        posted = await post(client, destination, header, blocks=blocks)
        delivered = posted is not None
    # Insert after the Slack call so an overlapping scheduler retry can't pick
    # up an in-flight submission and post it twice.
    submission_id = db.add_form_submission(
        form_id, stored_user, answers, header, delivered=delivered
    )
    if not delivered:
        db.record_form_delivery_failure(submission_id)
    source = str(row.get("channel_id") or "")
    if delivered:
        message = "submitted - thanks!"
    else:
        message = (
            f"your response was saved, but i couldn't post it to "
            f"<#{destination}> yet - it will retry automatically in the background."
        )
    await post_ephemeral(
        client,
        source or user_id,
        user_id,
        message,
    )


async def retry_form_deliveries(client=None) -> int:
    """Retry posting stored form submissions whose Slack delivery failed."""
    db = runtime.db
    if db is None:
        return 0
    target_client = client or getattr(runtime, "client", None)
    if target_client is None:
        return 0
    try:
        pending = db.pending_form_deliveries(20)
    except Exception:  # noqa: BLE001 - never break the scheduler tick
        logger.exception("could not load pending form deliveries")
        return 0
    delivered = 0
    for submission in pending:
        submission_id = int(submission.get("id") or 0)
        form_id = str(submission.get("form_id") or "")
        row = db.form(form_id)
        if not form_id or submission_id <= 0:
            continue
        if row is None:
            db.record_form_delivery_failure(submission_id)
            continue
        try:
            answers = json.loads(str(submission.get("answers_json") or "[]"))
        except (TypeError, ValueError):
            answers = []
        if not isinstance(answers, list):
            answers = []
        header, blocks = _form_response_blocks(
            row, answers, str(submission.get("user_id") or "")
        )
        destination = str(
            row.get("destination_channel_id") or row.get("channel_id") or ""
        )
        result = None
        if destination:
            try:
                result = await post(
                    target_client, destination, header, blocks=blocks
                )
            except Exception:  # noqa: BLE001
                result = None
        if result is not None:
            db.mark_form_delivered(submission_id)
            delivered += 1
        else:
            db.record_form_delivery_failure(submission_id)
    return delivered


# ---------------------------------------------------------------- shift boards
def new_shift_board_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.shift_board(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_shift_board(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    slots: list[dict[str, Any]],
    created_by: str = "",
) -> str:
    board_id = new_shift_board_id(db)
    db.create_shift_board(
        board_id, channel_id, title, description, slots, created_by
    )
    return board_id


def _decode_slots(row: dict[str, Any]) -> list[dict[str, Any]]:
    raw = row.get("slots_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, list):
        return []
    slots: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slots.append(
            {
                "label": str(item.get("label") or "slot")[:80],
                "capacity": max(1, min(20, int(item.get("capacity") or 1))),
            }
        )
    return slots


def _shift_blocks(
    row: dict[str, Any], slots: list[dict[str, Any]], claims: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "sign up"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}}
    ]
    by_slot: dict[int, list[str]] = {}
    for claim in claims:
        try:
            index = int(claim.get("slot_index"))
        except (TypeError, ValueError):
            continue
        by_slot.setdefault(index, []).append(str(claim.get("user_id") or ""))
    for index, slot in enumerate(slots):
        users = [user for user in by_slot.get(index, []) if user]
        capacity = int(slot.get("capacity") or 1)
        label = escape_mrkdwn(str(slot.get("label") or f"slot {index + 1}"))
        if users:
            shown = ", ".join(f"<@{user}>" for user in users[:30])
            if len(users) > 30:
                shown += f" and {len(users) - 30} more"
        else:
            shown = "open"
        line = f"*{label}* ({len(users)}/{capacity})\n{shown}"
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": line[:2900]}}
        )
    buttons = []
    for index, slot in enumerate(slots[:10]):
        label = str(slot.get("label") or f"slot {index + 1}")
        buttons.append(
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": f"claim: {label}"[:75],
                    "emoji": True,
                },
                "style": "primary",
                "action_id": f"{SHIFT_CLAIM_ACTION}_{index}",
                "value": f"{row['id']}:{index}",
            }
        )
    for start in range(0, len(buttons), 5):
        blocks.append(
            {"type": "actions", "elements": buttons[start : start + 5]}
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "leave my slot"},
                    "action_id": SHIFT_LEAVE_ACTION,
                    "value": str(row["id"]),
                }
            ],
        }
    )
    return blocks


def shift_board_message(
    db, board_id: str
) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.shift_board(board_id)
    if row is None:
        return None
    text = f"shift board: {escape_mrkdwn(str(row.get('title') or board_id))}"
    slots = _decode_slots(row)
    return text, _shift_blocks(row, slots, db.shift_claims(board_id))


async def _refresh_shift_for(client, body, board_id: str) -> None:
    db = runtime.db
    if db is None:
        return
    row = db.shift_board(board_id)
    if row is None:
        return
    payload = shift_board_message(db, board_id)
    if payload is None:
        return
    channel = ((body or {}).get("channel") or {}).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is not None and channel and ts:
        await update(client, str(channel), str(ts), payload[0], blocks=payload[1])


async def on_shift_claim(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    raw = str(action.get("value") or "").strip()
    if not user_id or not raw or runtime.db is None:
        return
    if is_banned(user_id):
        return
    try:
        board_id, index_s = raw.rsplit(":", 1)
        slot_index = int(index_s)
    except (ValueError, AttributeError):
        return
    row = runtime.db.shift_board(board_id)
    if row is None:
        await _reply(body, respond, client, "that shift board is no longer available.")
        return
    slots = _decode_slots(row)
    if not (0 <= slot_index < len(slots)):
        await _reply(body, respond, client, "that slot is no longer available.")
        return
    label = escape_mrkdwn(str(slots[slot_index].get("label") or "that slot"))
    result = runtime.db.claim_shift(board_id, slot_index, user_id)
    if result == "added":
        await _refresh_shift_for(client, body, board_id)
        await _reply(body, respond, client, f"you claimed *{label}*.")
    elif result == "moved":
        await _refresh_shift_for(client, body, board_id)
        await _reply(body, respond, client, f"moved you to *{label}*.")
    elif result == "already":
        await _reply(body, respond, client, f"you already claimed *{label}*.")
    elif result == "full":
        await _reply(body, respond, client, f"*{label}* is full right now.")
    else:
        await _reply(body, respond, client, "that shift board is no longer available.")


async def on_shift_leave(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    board_id = str(action.get("value") or "").strip()
    if not user_id or not board_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.shift_board(board_id)
    if row is None:
        await _reply(body, respond, client, "that shift board is no longer available.")
        return
    result = runtime.db.leave_shift(board_id, user_id)
    if result == "removed":
        await _refresh_shift_for(client, body, board_id)
        await _reply(body, respond, client, "released your slot.")
    else:
        await _reply(body, respond, client, "you didn't have a slot on that board.")


# ----------------------------------------------------------------- task claims
def new_claim_button_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.claim_button(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_claim_button(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    created_by: str = "",
) -> str:
    claim_id = new_claim_button_id(db)
    db.create_claim_button(
        claim_id, channel_id, title, description, created_by
    )
    return claim_id


def claim_button_blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "claim this"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    claimed_by = str(row.get("claimed_by") or "").strip()
    status = (
        f"*Claimed by <@{claimed_by}>*"
        if claimed_by
        else "*Unclaimed* - press below to claim it."
    )
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": status}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": ":raising_hand: claim / release",
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": CLAIM_TOGGLE_ACTION,
                    "value": str(row["id"]),
                }
            ],
        },
    ]


def claim_button_message(
    db, claim_id: str
) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.claim_button(claim_id)
    if row is None:
        return None
    text = f"claim: {escape_mrkdwn(str(row.get('title') or claim_id))}"
    return text, claim_button_blocks(row)


async def _refresh_claim_for(client, body, claim_id: str) -> None:
    db = runtime.db
    if db is None:
        return
    row = db.claim_button(claim_id)
    if row is None:
        return
    payload = claim_button_message(db, claim_id)
    if payload is None:
        return
    channel = ((body or {}).get("channel") or {}).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is not None and channel and ts:
        await update(client, str(channel), str(ts), payload[0], blocks=payload[1])


async def on_claim_toggle(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    claim_id = str(action.get("value") or "").strip()
    if not user_id or not claim_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.claim_button(claim_id)
    if row is None:
        await _reply(body, respond, client, "that claim button is no longer available.")
        return
    result, claimant = runtime.db.toggle_claim_button(claim_id, user_id)
    title = escape_mrkdwn(str(row.get("title") or "it"))
    if result == "claimed":
        await _refresh_claim_for(client, body, claim_id)
        await _reply(body, respond, client, f"you claimed *{title}*.")
    elif result == "released":
        await _refresh_claim_for(client, body, claim_id)
        await _reply(body, respond, client, f"released *{title}*.")
    elif result == "taken":
        await _reply(
            body,
            respond,
            client,
            f"*{title}* is already claimed by <@{claimant}>.",
        )
    else:
        await _reply(body, respond, client, "that claim button is no longer available.")


# --------------------------------------------------------------- signup boards
def new_signup_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.signup(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_signup(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    capacity: int | None = None,
    waitlist: bool = False,
    closes_at: float | None = None,
    created_by: str = "",
) -> str:
    signup_id = new_signup_id(db)
    db.create_signup(
        signup_id,
        channel_id,
        title,
        description,
        capacity,
        created_by,
        waitlist=waitlist,
        closes_at=closes_at,
    )
    return signup_id


def _signup_blocks(
    row: dict[str, Any],
    members: list[str],
    waitlist_members: list[str] | None = None,
) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "sign up"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    closed = bool(row.get("closed"))
    waitlist_on = bool(row.get("waitlist"))
    waiting = list(waitlist_members or [])
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    capacity = row.get("capacity")
    capacity_text = f"/{capacity}" if capacity else ""
    closes_at = row.get("closes_at")
    closes_note = ""
    if not closed and closes_at:
        try:
            timestamp = int(float(closes_at))
            fallback = datetime.fromtimestamp(timestamp, tzinfo()).strftime(
                "%Y-%m-%d %H:%M"
            )
            closes_note = f" · closes <t:{timestamp}:f|{fallback}>"
        except (TypeError, ValueError, OverflowError, OSError):
            closes_note = ""
    closed_note = " · closed" if closed else closes_note
    if members:
        shown = ", ".join(f"<@{user_id}>" for user_id in members[:40])
        if len(members) > 40:
            shown += f" and {len(members) - 40} more"
        roster = f"*{len(members)}{capacity_text} signed up{closed_note}*\n{shown}"
    else:
        roster = (
            f"*0{capacity_text} signed up{closed_note}*\nno one yet - be first!"
            if capacity
            else f"*0 signed up{closed_note}*\nno one yet - be first!"
        )
    buttons: list[dict[str, Any]] = []
    if not closed:
        is_full = capacity is not None and len(members) >= int(capacity)
        if not is_full:
            buttons.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "sign me up", "emoji": True},
                    "style": "primary",
                    "action_id": SIGNUP_JOIN_ACTION,
                    "value": str(row["id"]),
                }
            )
        elif waitlist_on:
            buttons.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "join waitlist", "emoji": True},
                    "style": "primary",
                    "action_id": SIGNUP_JOIN_ACTION,
                    "value": str(row["id"]),
                }
            )
        if members or waiting:
            buttons.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "leave", "emoji": True},
                    "action_id": SIGNUP_LEAVE_ACTION,
                    "value": str(row["id"]),
                }
            )
        buttons.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "close signup"},
                "action_id": SIGNUP_CLOSE_ACTION,
                "value": str(row["id"]),
            }
        )
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": roster[:2900]}},
    ]
    if waitlist_on and waiting:
        shown_wait = ", ".join(f"<@{user_id}>" for user_id in waiting[:40])
        if len(waiting) > 40:
            shown_wait += f" and {len(waiting) - 40} more"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Waitlist ({len(waiting)})*\n{shown_wait}"[:2900],
                },
            }
        )
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})
    return blocks


def signup_message(
    db, signup_id: str
) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.signup(signup_id)
    if row is None:
        return None
    text = f"signup: {escape_mrkdwn(str(row.get('title') or signup_id))}"
    return text, _signup_blocks(
        row, db.signup_members(signup_id), db.signup_waitlist(signup_id)
    )


def _signup_state_token(db, signup_id: str) -> str:
    row = db.signup(signup_id)
    if row is None:
        return ""
    return "|".join(
        (
            str(row.get("closed")),
            str(row.get("closes_at")),
            ",".join(db.signup_members(signup_id)),
            ",".join(db.signup_waitlist(signup_id)),
        )
    )


async def _refresh_signup_for(client, body, signup_id: str) -> bool:
    db = runtime.db
    if db is None:
        return False
    row = db.signup(signup_id)
    if row is None:
        return False
    payload = signup_message(db, signup_id)
    if payload is None:
        return False
    channel = (
        (body or {}).get("channel") or {}
    ).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is None or not channel or not ts:
        return False
    before = _signup_state_token(db, signup_id)
    ok = False
    try:
        ok = bool(
            await update(
                client, str(channel), str(ts), payload[0], blocks=payload[1]
            )
        )
    except Exception:  # noqa: BLE001 - queue the failed card refresh
        ok = False
    after = _signup_state_token(db, signup_id)
    if ok and after == before:
        db.clear_refresh("signup", signup_id)
    elif ok:
        # State changed while this older snapshot was in flight; keep a cleanup
        # refresh queued so the card catches up with the latest state.
        db.queue_refresh("signup", signup_id)
    else:
        db.queue_refresh("signup", signup_id)
    return ok


async def on_signup_join(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    signup_id = str(action.get("value") or "").strip()
    if not user_id or not signup_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.signup(signup_id)
    if row is None:
        await _reply(body, respond, client, "that signup is no longer available.")
        return
    if row.get("closed"):
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, "that signup is closed.")
        return
    result = runtime.db.join_signup(signup_id, user_id)
    title = escape_mrkdwn(str(row.get("title") or "the signup"))
    if result == "closed":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, "that signup is closed.")
    elif result == "added":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, f"you're signed up for *{title}*.")
    elif result == "waitlisted":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, f"*{title}* is full - you're on the waitlist.")
    elif result == "already_waitlisted":
        await _reply(
            body, respond, client, f"you're already on the waitlist for *{title}*."
        )
    elif result == "already":
        await _reply(body, respond, client, f"you're already signed up for *{title}*.")
    elif result == "full":
        await _reply(body, respond, client, f"*{title}* is full right now.")
    else:
        await _reply(body, respond, client, "that signup is no longer available.")


async def on_signup_leave(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    signup_id = str(action.get("value") or "").strip()
    if not user_id or not signup_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.signup(signup_id)
    if row is None:
        await _reply(body, respond, client, "that signup is no longer available.")
        return
    if row.get("closed"):
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, "that signup is closed.")
        return
    result = runtime.db.leave_signup(signup_id, user_id)
    title = escape_mrkdwn(str(row.get("title") or "the signup"))
    if result == "closed":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, "that signup is closed.")
    elif result == "removed":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, f"removed you from *{title}*.")
    elif result == "removed_waitlist":
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, f"removed you from the waitlist for *{title}*.")
    else:
        await _reply(body, respond, client, f"you weren't signed up for *{title}*.")


async def _refresh_signup_message(client, signup_id: str) -> bool:
    db = runtime.db
    if db is None or client is None:
        return False
    row = db.signup(signup_id)
    if row is None:
        return False
    payload = signup_message(db, signup_id)
    channel = str(row.get("channel_id") or "")
    ts = str(row.get("message_ts") or "")
    if not payload or not channel or not ts:
        return False
    before = _signup_state_token(db, signup_id)
    try:
        ok = bool(
            await update(client, channel, ts, payload[0], blocks=payload[1])
        )
    except Exception:  # noqa: BLE001
        return False
    if not ok:
        return False
    if _signup_state_token(db, signup_id) == before:
        db.clear_refresh("signup", signup_id)
    else:
        db.queue_refresh("signup", signup_id)
    return True


async def _retry_queued_signups(client) -> None:
    db = runtime.db
    if db is None or client is None:
        return
    try:
        queued = db.queued_refreshes("signup", 50)
    except Exception:  # noqa: BLE001
        return
    for item in queued:
        signup_id = str(item.get("item_id") or "")
        if not signup_id:
            continue
        row = db.signup(signup_id)
        if row is None or not row.get("message_ts") or not row.get("channel_id"):
            db.clear_refresh("signup", signup_id)
            continue
        if not await _refresh_signup_message(client, signup_id):
            db.record_refresh_failure("signup", signup_id)


async def close_expired_signups(client=None) -> int:
    """Close signups whose deadline passed and refresh their messages."""
    db = runtime.db
    if db is None:
        return 0
    now = time.time()
    closed = 0
    try:
        due = db.due_open_signups(now)
    except Exception:  # noqa: BLE001 - never break the scheduler tick
        logger.exception("could not check due signups")
        return 0
    target_client = client or getattr(runtime, "client", None)
    for row in due:
        signup_id = str(row.get("id") or "")
        if not signup_id:
            continue
        if not db.close_signup(signup_id):
            continue
        closed += 1
        if target_client is None or not await _refresh_signup_message(
            target_client, signup_id
        ):
            db.queue_refresh("signup", signup_id)
    await _retry_queued_signups(target_client)
    return closed


async def on_signup_close(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    signup_id = str(action.get("value") or "").strip()
    if not user_id or not signup_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.signup(signup_id)
    if row is None:
        await _reply(body, respond, client, "that signup is no longer available.")
        return
    settings = runtime.settings
    is_admin = False
    try:
        is_admin = bool(settings.is_admin(user_id))
    except Exception:  # noqa: BLE001 - mock settings in tests
        is_admin = False
    is_staff = user_id == getattr(settings, "owner_user_id", "") or is_admin
    if row.get("created_by") != user_id and not is_staff:
        if row.get("closed"):
            await _reply(body, respond, client, "that signup is already closed.")
        else:
            await _reply(
                body, respond, client, "only the signup creator or an admin can close it."
            )
        return
    if row.get("closed"):
        await _refresh_signup_for(client, body, signup_id)
        await _reply(body, respond, client, "that signup is already closed.")
        return
    runtime.db.close_signup(signup_id)
    await _refresh_signup_for(client, body, signup_id)
    title = escape_mrkdwn(str(row.get("title") or "the signup"))
    await _reply(body, respond, client, f"closed *{title}*.")


# --------------------------------------------------------------- check-in boards
def new_checkin_id(db) -> str:
    for _ in range(10):
        candidate = secrets.token_hex(3)
        if db.checkin(candidate) is None:
            return candidate
    return secrets.token_hex(5)


def create_checkin(
    db,
    *,
    channel_id: str,
    title: str,
    description: str = "",
    created_by: str = "",
) -> str:
    checkin_id = new_checkin_id(db)
    db.create_checkin(
        checkin_id, channel_id, title, description, created_by
    )
    return checkin_id


def _checkin_blocks(row: dict[str, Any], members: list[str]) -> list[dict[str, Any]]:
    title = escape_mrkdwn(str(row.get("title") or "check in"))
    description = escape_mrkdwn(str(row.get("description") or "")).strip()
    head = f"*{title}*"
    if description:
        head += f"\n{description}"
    if members:
        shown = ", ".join(f"<@{user_id}>" for user_id in members[:60])
        if len(members) > 60:
            shown += f" and {len(members) - 60} more"
        roster = f"*{len(members)} checked in*\n{shown}"
    else:
        roster = "*0 checked in*\nnobody yet - press below."
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": head[:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": roster[:2900]}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": ":white_check_mark: check in / undo",
                        "emoji": True,
                    },
                    "style": "primary",
                    "action_id": CHECKIN_ACTION,
                    "value": str(row["id"]),
                }
            ],
        },
    ]


def checkin_message(
    db, checkin_id: str
) -> tuple[str, list[dict[str, Any]]] | None:
    row = db.checkin(checkin_id)
    if row is None:
        return None
    text = f"check-in: {escape_mrkdwn(str(row.get('title') or checkin_id))}"
    return text, _checkin_blocks(row, db.checkin_members(checkin_id))


async def _refresh_checkin_for(client, body, checkin_id: str) -> None:
    db = runtime.db
    if db is None:
        return
    row = db.checkin(checkin_id)
    if row is None:
        return
    payload = checkin_message(db, checkin_id)
    if payload is None:
        return
    channel = ((body or {}).get("channel") or {}).get("id") or row.get("channel_id")
    ts = ((body or {}).get("message") or {}).get("ts") or row.get("message_ts")
    if client is not None and channel and ts:
        await update(
            client, str(channel), str(ts), payload[0], blocks=payload[1]
        )


async def on_checkin_toggle(ack, body, action, client, respond) -> None:
    await ack()
    user_id = (body.get("user") or {}).get("id")
    checkin_id = str(action.get("value") or "").strip()
    if not user_id or not checkin_id or runtime.db is None:
        return
    if is_banned(user_id):
        return
    row = runtime.db.checkin(checkin_id)
    if row is None:
        await _reply(body, respond, client, "that check-in is no longer available.")
        return
    result = runtime.db.toggle_checkin(checkin_id, user_id)
    title = escape_mrkdwn(str(row.get("title") or "the check-in"))
    if result == "added":
        await _refresh_checkin_for(client, body, checkin_id)
        await _reply(body, respond, client, f"checked in for *{title}*.")
    elif result == "removed":
        await _refresh_checkin_for(client, body, checkin_id)
        await _reply(body, respond, client, f"removed your check-in for *{title}*.")
    else:
        await _reply(body, respond, client, "that check-in is no longer available.")


__all__ = [
    "CHECKIN_ACTION",
    "CLAIM_TOGGLE_ACTION",
    "COUNTER_ADD_ACTION",
    "COUNTER_RESET_ACTION",
    "FORM_MODAL_CALLBACK",
    "FORM_OPEN_ACTION",
    "GROUP_JOIN_ACTION",
    "RAFFLE_DRAW_ACTION",
    "RAFFLE_ENTER_ACTION",
    "GROUP_LEAVE_ACTION",
    "INFO_ACTION",
    "INVITE_ACTION",
    "LINK_ACTION",
    "REMINDER_ACTION",
    "ROLE_TOGGLE_ACTION",
    "SHIFT_CLAIM_ACTION",
    "SHIFT_LEAVE_ACTION",
    "SIGNUP_CLOSE_ACTION",
    "SIGNUP_JOIN_ACTION",
    "SIGNUP_LEAVE_ACTION",
    "checkin_message",
    "claim_button_blocks",
    "claim_button_message",
    "create_checkin",
    "counter_blocks",
    "counter_message",
    "create_claim_button",
    "create_counter",
    "create_form",
    "create_info_button",
    "create_raffle",
    "create_reminder_button",
    "create_shift_board",
    "close_expired_signups",
    "create_signup",
    "form_message",
    "form_modal_view",
    "group_button_blocks",
    "group_join_text",
    "group_label",
    "group_leave_text",
    "info_button_blocks",
    "invite_button_blocks",
    "link_button_blocks",
    "match_usergroup",
    "new_checkin_id",
    "new_claim_button_id",
    "new_counter_id",
    "new_form_id",
    "new_info_id",
    "new_raffle_id",
    "new_reminder_button_id",
    "new_shift_board_id",
    "new_signup_id",
    "on_checkin_toggle",
    "on_claim_toggle",
    "on_counter_add",
    "on_counter_reset",
    "on_form_open",
    "on_form_submit",
    "on_group_join",
    "on_group_leave",
    "on_info_open",
    "on_invite_join",
    "on_link_ack",
    "on_raffle_draw",
    "on_raffle_enter",
    "on_reminder_set",
    "on_role_toggle",
    "on_shift_claim",
    "on_shift_leave",
    "on_signup_close",
    "on_signup_join",
    "on_signup_leave",
    "raffle_blocks",
    "raffle_message",
    "register",
    "reminder_button_blocks",
    "retry_form_deliveries",
    "resolve_ping_group",
    "role_picker_blocks",
    "shift_board_message",
    "signup_message",
]
