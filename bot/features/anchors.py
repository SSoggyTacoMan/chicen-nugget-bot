"""A pinned channel guide that stays at the bottom, with an approval gate.

Any single admin can propose a new anchor text, but it only goes live when the
configured number of admins (default two, proposer counts) approve it. Reposts
are coalesced and rate-limited, the new copy is posted before the old one is
removed, and joins/leaves/bot messages never trigger a repost.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from bot.db import iso, utcnow
from bot.features.access import admin_channel_id
from bot.runtime import runtime
from bot.slack_api import all_channels, error_code, post, post_ephemeral, update
from bot.utils.text import disarm_broadcasts, disarm_mentions, escape_mrkdwn, extract_id

logger = logging.getLogger(__name__)

MIN_REPOST_SECONDS = 60
DEFAULT_APPROVALS = 2
DEFAULT_EXPIRY_DAYS = 21
MAX_ANCHOR_CHARS = 3000
_REPOST_SUBTYPES = {"file_share", "me_message", "thread_broadcast"}

_last_repost: dict[str, float] = {}
_APPLY_LOCK_MAX = 256
_LAST_REPOST_TTL = 86400.0
_repost_tasks: dict[str, asyncio.Task[None]] = {}


def _prune_tracking(now: float | None = None) -> None:
    """Bound the in-memory maps: locks per proposal and repost stamps per channel."""
    moment = time.monotonic() if now is None else now
    if len(_apply_locks) > _APPLY_LOCK_MAX:
        # only evict locks nobody holds right now; held ones finish their apply
        for key, lock in list(_apply_locks.items()):
            if not lock.locked():
                _apply_locks.pop(key, None)
    for key in [k for k, at in _last_repost.items() if moment - at >= _LAST_REPOST_TTL]:
        _last_repost.pop(key, None)
_apply_locks: dict[int, asyncio.Lock] = {}
_LAST = float("-inf")


def _required(db: Any) -> int:
    raw = db.kv_get("config:anchor_approvals") if db is not None else None
    try:
        value = int(raw) if raw is not None else DEFAULT_APPROVALS
    except (TypeError, ValueError):
        value = DEFAULT_APPROVALS
    return max(1, min(10, value))


def _expiry_days(db: Any) -> int:
    raw = db.kv_get("config:anchor_proposal_expiry_days") if db is not None else None
    try:
        value = int(raw) if raw is not None else DEFAULT_EXPIRY_DAYS
    except (TypeError, ValueError):
        value = DEFAULT_EXPIRY_DAYS
    return max(1, min(365, value))


def _is_staff(user_id: str) -> bool:
    settings = runtime.settings
    return user_id == settings.owner_user_id or settings.is_admin(user_id)


def _expired(proposal: dict[str, Any]) -> bool:
    raw = proposal.get("expires_at")
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires < utcnow()


async def _resolve_channel(client: Any, ref: str) -> str | None:
    channel_id = extract_id(ref, "#")
    if channel_id:
        return channel_id
    name = ref.lstrip("#").strip().lower()
    if not name:
        return None
    for channel in await all_channels(client):
        if str(channel.get("name") or "").lower() == name:
            return str(channel.get("id") or "")
    return None


async def _remove_message(
    client: Any, anchor: dict[str, Any]
) -> tuple[bool, str]:
    """Remove an anchor message; returns (ok, status)."""
    channel = str(anchor.get("channel_id") or "")
    ts = str(anchor.get("message_ts") or "")
    if not channel or not ts:
        return True, "already_missing"
    try:
        await client.chat_delete(channel=channel, ts=ts)
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        if code in {"message_not_found", "channel_not_found"}:
            return True, "already_missing"
        logger.debug("anchor cleanup failed for %s/%s: %s", channel, ts, code)
        return False, f"could not delete the anchor message ({code})"
    try:
        await client.pins_remove(channel=channel, timestamp=ts)
    except Exception:  # noqa: BLE001 - deleting the message already unpinned it
        pass
    return True, "removed"


async def _apply(
    client: Any, proposal: dict[str, Any], *, applied_by: str = ""
) -> tuple[bool, str]:
    """Post/pin the new anchor, then remove the old copy. Returns (ok, message)."""
    db = runtime.db
    if db is None:
        return False, "the database isn't ready."
    channel = str(proposal.get("channel_id") or "")
    text = str(proposal.get("text") or "").strip()
    if not channel or not text:
        return False, "the proposal has no channel or text."
    old = db.anchor(channel) or {}
    old_ts = str(old.get("message_ts") or "")
    posted = await post(
        client,
        channel,
        disarm_mentions(disarm_broadcasts(text)),
        unfurl_links=False,
    )
    new_ts = posted.get("ts") if isinstance(posted, dict) else None
    if not new_ts:
        return False, "could not post the new anchor; the old one is untouched."
    # Only update the stored anchor after the new message exists. Otherwise a
    # failed post leaves the database claiming text the channel never showed.
    db.upsert_anchor(
        channel,
        text,
        enabled=True,
        updated_by=applied_by or str(proposal.get("proposed_by") or ""),
    )
    db.set_anchor_posted_at(channel)
    db.set_anchor_message(channel, str(new_ts))
    try:
        await client.pins_add(channel=channel, timestamp=str(new_ts))
    except Exception:  # noqa: BLE001 - the text is still usable unpinned
        logger.warning("could not pin the anchor in %s", channel, exc_info=True)
    if old_ts and old_ts != str(new_ts):
        cleanup_ok, cleanup_msg = await _remove_message(
            client, {**old, "channel_id": channel, "message_ts": old_ts}
        )
        if not cleanup_ok:
            return (
                True,
                f"anchor updated in <#{channel}>, but the old message could not be removed: {cleanup_msg}",
            )
    return True, f"anchor updated in <#{channel}>."


def _review_blocks(
    proposal: dict[str, Any], approvers: list[str], required: int, days: int
) -> list[dict[str, Any]]:
    text = str(proposal.get("text") or "")
    # the proposal text is arbitrary user input in a channel message; escape it
    preview = escape_mrkdwn(text if len(text) <= 1800 else text[:1799] + "…")
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"Anchor proposal #{proposal['id']}"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"<#{proposal['channel_id']}> · proposed by <@{proposal['proposed_by']}>\n"
                    f">>> {preview}"
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"{len(approvers)}/{required} approvals · "
                        f"expires in {days} days · approvers: "
                        + (", ".join(f"<@{user}>" for user in approvers) or "none")
                    ),
                }
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "nugget_anchor_approve",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "style": "primary",
                    "value": str(proposal["id"]),
                },
                {
                    "type": "button",
                    "action_id": "nugget_anchor_deny",
                    "text": {"type": "plain_text", "text": "Deny"},
                    "style": "danger",
                    "value": str(proposal["id"]),
                },
            ],
        },
    ]


async def _post_review(client: Any, proposal: dict[str, Any], fallback_channel: str) -> None:
    db = runtime.db
    if db is None:
        return
    required = _required(db)
    approvers = db.anchor_approvers(int(proposal["id"]))
    channel = admin_channel_id() or fallback_channel
    text = f"anchor proposal #{proposal['id']} needs approval."
    blocks = _review_blocks(proposal, approvers, required, _expiry_days(db))
    response = await post(client, channel, text, blocks=blocks)
    ts = response.get("ts") if isinstance(response, dict) else None
    if not ts and channel != fallback_channel:
        channel = fallback_channel
        response = await post(client, channel, text, blocks=blocks)
        ts = response.get("ts") if isinstance(response, dict) else None
    if ts:
        db.set_anchor_proposal_message(int(proposal["id"]), channel, str(ts))


async def _update_review(
    client: Any, proposal: dict[str, Any], text: str
) -> None:
    channel = str(proposal.get("message_channel") or "")
    ts = str(proposal.get("message_ts") or "")
    if channel and ts:
        await update(client, channel, ts, text)


async def _apply_under_lock(
    client: Any, proposal_id: int, *, applied_by: str
) -> tuple[bool, str]:
    db = runtime.db
    if db is None:
        return False, "the database isn't ready."
    fresh = db.anchor_proposal(int(proposal_id))
    if fresh is None or fresh.get("status") != "pending":
        return False, "that proposal is no longer pending."
    if _expired(fresh):
        db.decide_anchor_proposal(int(proposal_id), "expired", applied_by)
        await _update_review(
            client, fresh, "this proposal expired and was not applied."
        )
        return False, "that proposal expired."
    required = _required(db)
    count = db.anchor_approval_count(int(proposal_id))
    if count < required:
        return False, f"{count}/{required} approvals so far."
    ok, message = await _apply(client, fresh, applied_by=applied_by)
    if ok:
        db.finish_anchor_applied(int(proposal_id), applied_by)
        await _update_review(
            client, fresh, f"applied by <@{applied_by}>. {message}"
        )
    return ok, message


async def _apply_if_ready(
    client: Any, proposal: dict[str, Any], *, applied_by: str
) -> tuple[bool, str]:
    db = runtime.db
    if db is None:
        return False, "the database isn't ready."
    proposal_id = int(proposal["id"])
    # Two admins can approve the final vote at the same time. Serialize per
    # proposal and re-read under the lock so only one request posts/pins.
    _prune_tracking()
    lock = _apply_locks.setdefault(proposal_id, asyncio.Lock())
    async with lock:
        return await _apply_under_lock(client, proposal_id, applied_by=applied_by)


async def deny_proposal(
    client: Any, proposal_id: int, user_id: str
) -> tuple[bool, str]:
    """Deny a proposal while holding the same per-proposal apply lock."""
    db = runtime.db
    if db is None:
        return False, "the database isn't ready."
    _prune_tracking()
    lock = _apply_locks.setdefault(int(proposal_id), asyncio.Lock())
    async with lock:
        fresh = db.anchor_proposal(int(proposal_id))
        if fresh is None or fresh.get("status") != "pending":
            return False, "that proposal is not pending."
        if _expired(fresh):
            db.decide_anchor_proposal(int(proposal_id), "expired", user_id)
            await _update_review(
                client, fresh, "this proposal expired and was not applied."
            )
            return False, "that proposal expired."
        db.decide_anchor_proposal(int(proposal_id), "denied", user_id)
        await _update_review(
            client, fresh, f"denied by <@{user_id}>. nothing changed."
        )
        return True, "denied. nothing changed."


async def approve_proposal(
    client: Any, proposal_id: int, user_id: str
) -> tuple[bool, str]:
    """Approve a proposal; an existing approver may retry a ready apply."""
    db = runtime.db
    if db is None:
        return False, "the database isn't ready."
    _prune_tracking()
    lock = _apply_locks.setdefault(int(proposal_id), asyncio.Lock())
    async with lock:
        proposal = db.anchor_proposal(int(proposal_id))
        if proposal is None or proposal.get("status") != "pending":
            return False, "that proposal is not pending."
        if _expired(proposal):
            db.decide_anchor_proposal(int(proposal_id), "expired", user_id)
            await _update_review(
                client, proposal, "this proposal expired and was not applied."
            )
            return False, "that proposal expired."
        added = db.approve_anchor_proposal(int(proposal_id), user_id)
        if not added:
            count = db.anchor_approval_count(int(proposal_id))
            required = _required(db)
            if count < required:
                return False, f"you already approved #{proposal_id} ({count}/{required})."
        return await _apply_under_lock(client, int(proposal_id), applied_by=user_id)


async def cmd_anchor(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    db = runtime.db
    if not _is_staff(user_id):
        await post_ephemeral(
            client, channel_id, user_id, "only the owner/admin can manage anchors."
        )
        return
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = (action or "status").lower()
    rest = rest.strip()

    if action in {"status", "list", ""}:
        anchors = db.anchors()
        if not anchors:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "no anchors yet. propose one with `/nugget anchor propose #channel <text>`.",
            )
            return
        lines = ["*channel anchors*"]
        for anchor in anchors:
            state = "on" if anchor.get("enabled") else "off"
            preview = " ".join(str(anchor.get("text") or "").split())[:100]
            lines.append(f"• <#{anchor['channel_id']}> · `{state}` · {escape_mrkdwn(preview)}")
            proposal = db.pending_anchor_proposal(str(anchor["channel_id"]))
            if proposal:
                count = db.anchor_approval_count(int(proposal["id"]))
                lines.append(
                    f"   pending #{proposal['id']} · {count}/{_required(db)} approvals"
                )
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return

    if action == "propose":
        ref, _, body = rest.partition(" ")
        body = body.strip()
        target = await _resolve_channel(client, ref)
        if not target:
            await post_ephemeral(
                client, channel_id, user_id, "use `/nugget anchor propose #channel <text>`."
            )
            return
        if not body:
            await post_ephemeral(client, channel_id, user_id, "the anchor text is empty.")
            return
        if len(body) > MAX_ANCHOR_CHARS:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                f"that anchor is longer than {MAX_ANCHOR_CHARS} chars.",
            )
            return
        existing = db.pending_anchor_proposal(target)
        if existing:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                f"<#{target}> already has pending proposal #{existing['id']}.",
            )
            return
        expires_at = iso(utcnow() + timedelta(days=_expiry_days(db)))
        proposal_id = db.create_anchor_proposal(target, body, user_id, expires_at)
        db.approve_anchor_proposal(proposal_id, user_id)
        proposal = db.anchor_proposal(proposal_id) or {}
        if _required(db) <= 1:
            ok, message = await _apply_if_ready(client, proposal, applied_by=user_id)
            await post_ephemeral(client, channel_id, user_id, message)
            return
        await _post_review(client, proposal, channel_id)
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            f"proposal #{proposal_id} created. it needs {_required(db)} approvals; yours counts.",
        )
        return

    if action in {"approve", "deny"}:
        try:
            proposal_id = int(rest.split()[0])
        except (IndexError, ValueError):
            await post_ephemeral(
                client, channel_id, user_id, f"use `/nugget anchor {action} <id>`."
            )
            return
        if action == "deny":
            _ok, message = await deny_proposal(client, proposal_id, user_id)
            await post_ephemeral(client, channel_id, user_id, message)
            return
        _ok, message = await approve_proposal(client, proposal_id, user_id)
        await post_ephemeral(client, channel_id, user_id, message)
        return

    if action in {"on", "off"}:
        target = await _resolve_channel(client, rest.split()[0] if rest else "")
        if not target:
            await post_ephemeral(client, channel_id, user_id, f"use `/nugget anchor {action} #channel`.")
            return
        anchor = db.anchor(target)
        if anchor is None:
            await post_ephemeral(client, channel_id, user_id, f"<#{target}> has no anchor.")
            return
        if action == "off":
            db.set_anchor_enabled(target, False)
            cleanup_ok, cleanup_msg = await _remove_message(client, anchor)
            if not cleanup_ok:
                await post_ephemeral(
                    client,
                    channel_id,
                    user_id,
                    f"anchor off in <#{target}> (future reposts stopped), but the "
                    f"existing message couldn't be removed: {cleanup_msg}. "
                    "the stored anchor was kept for cleanup.",
                )
                return
            note = " (message was already gone)" if cleanup_msg == "already_missing" else ""
            await post_ephemeral(
                client, channel_id, user_id, f"anchor off in <#{target}>{note}."
            )
            return
        ok, message = await _apply(client, {**anchor, "channel_id": target}, applied_by=user_id)
        await post_ephemeral(client, channel_id, user_id, message)
        return

    if action in {"remove", "delete"}:
        target = await _resolve_channel(client, rest.split()[0] if rest else "")
        if not target:
            await post_ephemeral(client, channel_id, user_id, "use `/nugget anchor remove #channel`.")
            return
        anchor = db.anchor(target)
        if anchor is None:
            await post_ephemeral(client, channel_id, user_id, f"<#{target}> has no anchor.")
            return
        cleanup_ok, cleanup_msg = await _remove_message(client, anchor)
        if not cleanup_ok:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                f"couldn't remove the anchor message: {cleanup_msg}. the anchor was kept.",
            )
            return
        removed = db.delete_anchor(target)
        note = " (message was already gone)" if cleanup_msg == "already_missing" else ""
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            f"anchor removed from <#{target}>{note}." if removed else f"<#{target}> has no anchor.",
        )
        return

    if action == "repost":
        target = await _resolve_channel(client, rest.split()[0] if rest else "")
        anchor = db.anchor(target) if target else None
        if not target or anchor is None:
            await post_ephemeral(client, channel_id, user_id, "use `/nugget anchor repost #channel`.")
            return
        ok, message = await _apply(client, {**anchor, "channel_id": target}, applied_by=user_id)
        await post_ephemeral(client, channel_id, user_id, message)
        return

    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "anchor commands: `status`, `propose #channel <text>`, `approve <id>`, `deny <id>`, `on|off #channel`, `repost #channel`, `remove #channel`.",
    )


def _schedule_repost(channel: str, client: Any) -> None:
    task = _repost_tasks.get(channel)
    if task is not None and not task.done():
        return
    _repost_tasks[channel] = asyncio.create_task(_delayed_repost(channel, client))


async def _delayed_repost(channel: str, client: Any) -> None:
    try:
        delay = max(
            0.0,
            MIN_REPOST_SECONDS - (time.monotonic() - _last_repost.get(channel, _LAST)),
        )
        if delay:
            await asyncio.sleep(delay)
        _last_repost[channel] = time.monotonic()
        await _repost(channel, client)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a repost must never break the message handler
        logger.exception("anchor repost failed in %s", channel)
    finally:
        _repost_tasks.pop(channel, None)


async def _repost(channel: str, client: Any) -> None:
    db = runtime.db
    if db is None:
        return
    anchor = db.anchor(channel)
    if not anchor or not anchor.get("enabled") or not anchor.get("text"):
        return
    await _apply(
        client,
        {
            "channel_id": channel,
            "text": anchor["text"],
            "proposed_by": anchor.get("updated_by") or "",
        },
        applied_by=anchor.get("updated_by") or "",
    )


async def on_anchor_message(event: dict[str, Any], client) -> None:
    db = runtime.db
    if db is None:
        return
    channel = event.get("channel") or ""
    if not channel:
        return
    anchor = db.anchor(channel)
    if not anchor or not anchor.get("enabled") or not anchor.get("text"):
        return
    subtype = event.get("subtype")
    if subtype and subtype not in _REPOST_SUBTYPES:
        return
    if event.get("bot_id"):
        return
    if event.get("thread_ts"):
        return
    ts = event.get("ts") or ""
    if ts and ts == str(anchor.get("message_ts") or ""):
        return
    _schedule_repost(channel, client)


async def on_anchor_approve(ack, body, client) -> None:
    await ack()
    await _button(body, client, approve=True)


async def on_anchor_deny(ack, body, client) -> None:
    await ack()
    await _button(body, client, approve=False)


async def _button(body: dict[str, Any], client: Any, *, approve: bool) -> None:
    db = runtime.db
    user_id = str((body.get("user") or {}).get("id") or "")
    channel = str((body.get("channel") or {}).get("id") or user_id)
    actions = body.get("actions") or []
    try:
        proposal_id = int(actions[0].get("value") or "") if actions else 0
    except (TypeError, ValueError):
        proposal_id = 0
    if db is None or not proposal_id:
        return
    if not _is_staff(user_id):
        await post_ephemeral(client, channel, user_id, "only the owner/admin can approve anchors.")
        return
    if not approve:
        _ok, message = await deny_proposal(client, proposal_id, user_id)
        if message == "that proposal is not pending.":
            await post_ephemeral(client, channel, user_id, message)
        return
    ok, message = await approve_proposal(client, proposal_id, user_id)
    if not ok:
        if "already approved" in message or message in {
            "that proposal is not pending.",
            "that proposal expired.",
        }:
            await post_ephemeral(client, channel, user_id, message)
        else:
            fresh = db.anchor_proposal(proposal_id) or {}
            if fresh.get("status") == "pending":
                await _update_review(client, fresh, message)
            else:
                await post_ephemeral(client, channel, user_id, message)


def register(app) -> None:
    # on_anchor_message is called by handlers.on_message: Bolt runs only one
    # listener per event.
    app.action("nugget_anchor_approve")(on_anchor_approve)
    app.action("nugget_anchor_deny")(on_anchor_deny)


__all__ = [
    "MIN_REPOST_SECONDS",
    "approve_proposal",
    "cmd_anchor",
    "deny_proposal",
    "on_anchor_message",
    "register",
]
