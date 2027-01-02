"""Ping Police: a private heads-up before someone pings a whole user group again.

When a message pings a user group (``<!subteam^...>``), every reply in its
thread notifies everyone in that group. Most of those replies are accidents.
Bot apps never receive ``user_typing``, but boi's user session does, so the bot
can warn the person privately while they are still typing, instead of DMing
them after the group has already been pinged again.

Rules are opt-in per channel and only the owner, admins and moderators can set
them (``/nugget pingpolice``):

- a group rule warns anyone typing in a thread that pinged that group;
- a channel rule warns anyone starting a new top-level message in a busy
  channel.

Typing events are only a best effort: Slack drops some, and it hides an
ephemeral in a thread that has no replies yet. So ``on_message`` also acts on
the reply itself. It reacts with ``REPLY_EMOJI``, and if the person hasn't seen
a warning it sends one then, when the thread is certain to have a reply.

``{count}`` in a rule's message becomes the group's (or channel's) member
count. Warnings are ephemeral, so only the person typing sees them. The bot
app sends them, so the bot app and boi both have to be in the channel.

The idea comes from Ingo Wolf's Ping Police (https://github.com/ingoau/ping-police).
This is a fresh implementation for chicen, not a translation of its code.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from bot.features import mutes
from bot.features.bans import is_banned
from bot.runtime import runtime
from bot.slack_api import error_code, post_ephemeral, usergroup_members
from bot.utils.text import (
    disarm_broadcasts,
    disarm_mentions,
    inline_code,
    is_ignored_message,
    redact_error,
)

logger = logging.getLogger(__name__)

ENABLED_KEY = "config:ping_police"
# Stored in place of a group id for the whole-channel rule. Group ids are
# uppercase and start with S, so it can't clash.
CHANNEL_TARGET = "channel"
# warnings.thread_ts for warnings about new top-level messages
TOP_LEVEL = "top"
COUNT = "{count}"

DEFAULT_GROUP_MESSAGE = (
    f"psst, every reply in here pings this whole group again ({COUNT} people). "
    "if they don't all need it, take it to the channel or a dm."
)
DEFAULT_CHANNEL_MESSAGE = (
    f"psst, this channel has {COUNT} members and a lot of them get notified for every "
    "new message. post if it's for everyone, and keep replies in threads."
)
MAX_MESSAGE = 1000
# Added to replies that just pinged the group again.
REPLY_EMOJI = "typing-here-pings-everyone"

THREAD_COOLDOWN = 60.0
# People chatting in a busy channel would otherwise be warned about nearly
# every message, so whole-channel warnings wait longer.
CHANNEL_COOLDOWN = 300.0
# The after-reply DM in threads.py stays quiet if we warned this recently.
RECENT_WARNING = 600.0
COUNT_TTL = 600.0
GROUP_LIST_TTL = 600.0
ACTIVE_THREAD_TTL = 86400.0
PRUNE_INTERVAL = 300.0

SUBTEAM_RE = re.compile(r"<!subteam\^([A-Z0-9]+)(?:\|[^>]*)?>")
_GROUP_ID_RE = re.compile(r"^S[A-Z0-9]{6,}$")

_cooldowns: dict[str, float] = {}
# Warnings still being prepared (count lookups, send), keyed like _cooldowns.
# Each claim is its own event, so an older call can't release a newer claim and
# a reply can wait for the typing warning that is already on its way.
_pending: dict[str, asyncio.Event] = {}
_warned: dict[tuple[str, str, str], float] = {}
_counts: dict[str, tuple[float, int]] = {}
# Threads seen with a reply. A typing warning only counts as seen in one of
# these, because Slack hides thread ephemerals until the first reply.
_active_threads: dict[tuple[str, str], float] = {}
_groups: tuple[float, list[dict[str, Any]]] | None = None
_rules: dict[str, list[dict[str, Any]]] | None = None
_last_prune = float("-inf")


def reset() -> None:
    """Forget every in-memory cache (tests, and after rule changes)."""
    global _groups, _rules, _last_prune
    _cooldowns.clear()
    _pending.clear()
    _warned.clear()
    _counts.clear()
    _active_threads.clear()
    _groups = None
    _rules = None
    _last_prune = float("-inf")


def _clear_rules() -> None:
    global _rules
    _rules = None


def enabled(db: Any) -> bool:
    """Master switch. On unless the owner turned it off."""
    if db is None:
        return False
    value = db.kv_get(ENABLED_KEY)
    return not (isinstance(value, str) and value.strip().lower() == "false")


def mentioned_groups(text: str | None) -> list[str]:
    return list(dict.fromkeys(SUBTEAM_RE.findall(text or "")))


def _rules_for(channel: str) -> list[dict[str, Any]]:
    """Rules for a channel. Typing frames are frequent, so rules live in memory."""
    global _rules
    db = runtime.db
    if db is None:
        return []
    if _rules is None:
        loaded: dict[str, list[dict[str, Any]]] = {}
        for row in db.ping_rules():
            loaded.setdefault(str(row["channel_id"]), []).append(row)
        _rules = loaded
    return _rules.get(channel, [])


def _is_channel(channel: str) -> bool:
    return bool(channel) and channel[0] in {"C", "G"}


def _target_label(target: str) -> str:
    return "the whole channel" if target == CHANNEL_TARGET else f"<!subteam^{target}>"


def default_message(target: str) -> str:
    return DEFAULT_CHANNEL_MESSAGE if target == CHANNEL_TARGET else DEFAULT_GROUP_MESSAGE


def resolve_message(message: str | None, target: str) -> str:
    return (message or "").strip() or default_message(target)


def render_warning(message: str | None, target: str, count: int | None) -> str:
    count_text = f"{count:,}" if count is not None else "lots of"
    text = disarm_mentions(disarm_broadcasts(resolve_message(message, target))).replace(COUNT, count_text)
    if target != CHANNEL_TARGET:
        text += f" (<!subteam^{target}>)"
    return text


def warning_blocks(lines: list[str]) -> list[dict[str, Any]]:
    # One section per rule keeps each under Slack's 3000 character limit.
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": line}} for line in lines
    ]
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "ping police · only you can see this",
                }
            ],
        }
    )
    return blocks


def recently_warned(channel: str, thread_ts: str, user: str, within: float = RECENT_WARNING) -> bool:
    warned_at = _warned.get((channel, thread_ts, user))
    return warned_at is not None and time.monotonic() - warned_at < within


def _ts_datetime(ts: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _still_wanted(db: Any, channel: str, user: str, thread_ts: str | None) -> bool:
    return not (
        not enabled(db)
        or is_banned(user)
        or db.is_opted_out(user)
        # A thread has its own mute key, so a muted channel is checked separately.
        or mutes.is_muted(db, channel)
        or mutes.is_muted(db, channel, thread_ts)
    )


def _thread_rules(db: Any, channel: str, thread_ts: str) -> list[dict[str, Any]]:
    """Enabled rules for the groups this thread has pinged."""
    rules = [rule for rule in _rules_for(channel) if rule.get("enabled")]
    if not rules:
        return []
    pinged = set(db.ping_thread_groups(channel, thread_ts))
    return [rule for rule in rules if rule["target"] in pinged]


def covers(channel: str, thread_ts: str) -> bool:
    """Whether ping police handles replies here, so the older DM guard shouldn't."""
    db = runtime.db
    return enabled(db) and bool(_thread_rules(db, channel, thread_ts))


def _prune(now: float) -> None:
    """Drop expired entries. Runs on every reply seen, so at most once per interval."""
    global _last_prune
    if now - _last_prune < PRUNE_INTERVAL:
        return
    _last_prune = now
    for key in [k for k, expiry in _cooldowns.items() if expiry <= now]:
        _cooldowns.pop(key, None)
    for key in [k for k, at in _warned.items() if now - at >= RECENT_WARNING]:
        _warned.pop(key, None)
    for key in [k for k, (at, _) in _counts.items() if now - at >= COUNT_TTL]:
        _counts.pop(key, None)
    for key in [k for k, at in _active_threads.items() if now - at >= ACTIVE_THREAD_TTL]:
        _active_threads.pop(key, None)


async def _member_count(channel: str, target: str) -> int | None:
    key = f"channel:{channel}" if target == CHANNEL_TARGET else target
    now = time.monotonic()
    cached = _counts.get(key)
    if cached and now - cached[0] < COUNT_TTL:
        return cached[1]
    count: int | None = None
    if target == CHANNEL_TARGET:
        for client in (runtime.client, runtime.user_client):
            if client is None:
                continue
            try:
                response = await client.conversations_info(
                    channel=channel, include_num_members=True
                )
                value = (response.get("channel") or {}).get("num_members")
                if isinstance(value, int):
                    count = value
                    break
            except Exception as exc:  # noqa: BLE001 - a missing count is fine
                logger.debug("ping police: conversations_info failed: %s", error_code(exc))
    elif runtime.user_client is not None:
        members = await usergroup_members(runtime.user_client, target)
        if members is not None:
            count = len(members)
    if count is not None:
        _counts[key] = (now, count)
    elif cached:
        return cached[1]  # a stale count beats none
    return count


# --------------------------------------------------------------- events


def note_message(event: dict[str, Any]) -> None:
    """Remember group pings, and mark warnings the author posted through.

    Called for every channel message that boi's gateway or the bot app sees.
    The same message usually arrives through both, so every write here is
    idempotent.
    """
    db = runtime.db
    if db is None:
        return
    channel = str(event.get("channel") or "")
    if not _is_channel(channel):
        return
    subtype = event.get("subtype")
    if subtype and subtype not in {"bot_message", "thread_broadcast", "file_share"}:
        return
    ts = str(event.get("ts") or "")
    thread_ts = str(event.get("thread_ts") or "")
    groups = mentioned_groups(event.get("text"))
    try:
        # Stored in every channel, so a rule added later still covers
        # threads that pinged the group before it existed.
        if groups and (thread_ts or ts):
            db.add_ping_thread_groups(channel, thread_ts or ts, groups)
        # Group pings are kept while paused, so threads started during a pause
        # are still covered after resume. Stats are not.
        if not enabled(db):
            return
        rules = _rules_for(channel)
        if not rules:
            return
        user = event.get("user")
        if not user or event.get("bot_id"):
            return
        is_reply = bool(thread_ts and thread_ts != ts)
        if is_reply:
            now = time.monotonic()
            _active_threads[(channel, thread_ts)] = now
            _prune(now)
        places: list[str] = []
        if is_reply:
            places.append(thread_ts)
        if (not is_reply or subtype == "thread_broadcast") and any(
            rule["target"] == CHANNEL_TARGET for rule in rules
        ):
            places.append(TOP_LEVEL)
        posted_at = _ts_datetime(ts)
        for place in places:
            db.mark_ping_warnings_ignored(channel, place, str(user), posted_at)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ping police: could not record message: %s", redact_error(str(exc), 160))


def _release(key: str, claim: asyncio.Event) -> None:
    if _pending.get(key) is claim:
        _pending.pop(key, None)
    claim.set()


async def on_typing(event: dict[str, Any]) -> None:
    """Warn someone who started typing where they would ping a lot of people."""
    db = runtime.db
    client = runtime.client
    if db is None or client is None or not enabled(db):
        return
    channel = str(event.get("channel") or "")
    user = str(event.get("user") or "")
    if not _is_channel(channel) or not user:
        return
    if user in {runtime.user_id, runtime.bot_user_id}:
        return
    thread_ts = str(event.get("thread_ts") or "") or None
    if thread_ts:
        applied = _thread_rules(db, channel, thread_ts)
        key, ttl = f"{channel}:{thread_ts}:{user}", THREAD_COOLDOWN
    else:
        applied = [
            rule
            for rule in _rules_for(channel)
            if rule.get("enabled") and rule["target"] == CHANNEL_TARGET
        ]
        key, ttl = f"{channel}:{user}", CHANNEL_COOLDOWN
    if not applied:
        return
    if not _still_wanted(db, channel, user, thread_ts):
        return

    now = time.monotonic()
    if _cooldowns.get(key, 0.0) > now or key in _pending:
        return
    # Claim the key before any await, so the typing frames that keep arriving
    # while we look up counts don't send duplicates. The cooldown only starts
    # once a warning is actually sent.
    _prune(now)
    claim = _pending[key] = asyncio.Event()
    visible = (channel, thread_ts) in _active_threads
    try:
        if await _send_warning(db, client, channel, user, thread_ts, applied):
            sent_at = time.monotonic()
            _cooldowns[key] = sent_at + ttl
            if thread_ts and visible:
                _warned[(channel, thread_ts, user)] = sent_at
    finally:
        _release(key, claim)


async def on_message(event: dict[str, Any], client: Any) -> None:
    """React to a reply that re-pinged a group, and warn its author if needed."""
    note_message(event)  # boi may be offline or not in this channel
    db = runtime.db
    if db is None or event.get("bot_id"):
        return
    if event.get("subtype") not in {None, "file_share", "thread_broadcast"}:
        return
    channel = str(event.get("channel") or "")
    user = str(event.get("user") or "")
    ts = str(event.get("ts") or "")
    thread_ts = str(event.get("thread_ts") or "")
    if not _is_channel(channel) or not user or not ts or not thread_ts or thread_ts == ts:
        return
    text = event.get("text") or ""
    if user in {runtime.user_id, runtime.bot_user_id} or is_ignored_message(text):
        return
    applied = _thread_rules(db, channel, thread_ts)
    if not applied or not _still_wanted(db, channel, user, thread_ts):
        return
    # Whoever writes the group ping out themselves meant to do it.
    if {str(rule["target"]) for rule in applied} & set(mentioned_groups(text)):
        return

    try:
        await client.reactions_add(channel=channel, timestamp=ts, name=REPLY_EMOJI)
    except Exception as exc:  # noqa: BLE001 - the warning below still matters
        if error_code(exc) != "already_reacted":
            logger.info("ping police: reaction failed in %s: %s", channel, error_code(exc))

    key = f"{channel}:{thread_ts}:{user}"
    # A typing warning may still be on its way. Wait to see whether it landed
    # where the author could see it, rather than sending a second one.
    while pending := _pending.get(key):
        await pending.wait()
    if recently_warned(channel, thread_ts, user):
        return
    _prune(time.monotonic())
    claim = _pending[key] = asyncio.Event()
    try:
        if await _send_warning(db, client, channel, user, thread_ts, applied, dm_fallback=True):
            sent_at = time.monotonic()
            _warned[(channel, thread_ts, user)] = sent_at
            _cooldowns[key] = sent_at + THREAD_COOLDOWN
    finally:
        _release(key, claim)


async def _prepare_warning(
    db: Any,
    channel: str,
    user: str,
    thread_ts: str | None,
    applied: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """The rules to warn for and their text. Empty if the warning is off now."""
    lines: list[str] = []
    for rule in applied:
        target = str(rule["target"])
        count = (
            await _member_count(channel, target)
            if COUNT in resolve_message(rule.get("message"), target)
            else None
        )
        lines.append(render_warning(rule.get("message"), target, count))

    # The count lookups awaited: the switch, a mute or an opt-out may have
    # changed meanwhile.
    if not _still_wanted(db, channel, user, thread_ts):
        return [], []
    # Staff may also have disabled or removed a rule meanwhile: only warn for
    # the rules that are still on.
    live = {str(rule["target"]) for rule in _rules_for(channel) if rule.get("enabled")}
    kept = [i for i, rule in enumerate(applied) if str(rule["target"]) in live]
    return [applied[i] for i in kept], [lines[i] for i in kept]


async def _send_warning(
    db: Any,
    client: Any,
    channel: str,
    user: str,
    thread_ts: str | None,
    applied: list[dict[str, Any]],
    *,
    dm_fallback: bool = False,
) -> bool:
    """Send and record one warning. ``dm_fallback`` DMs it if Slack refuses the ephemeral."""
    applied, lines = await _prepare_warning(db, channel, user, thread_ts, applied)
    if not applied:
        return False

    # Record first, so a post that lands while the send is in flight still
    # counts as "posted anyway". Undone below if the send fails.
    place = thread_ts or TOP_LEVEL
    recorded: str | None = None
    try:
        recorded = db.record_ping_warnings(
            channel, place, user, [str(rule["target"]) for rule in applied]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("ping police: could not record warning: %s", redact_error(str(exc), 160))

    kwargs: dict[str, Any] = {"thread_ts": thread_ts} if thread_ts else {}
    blocks = warning_blocks(lines)
    try:
        if dm_fallback:
            sent = await post_ephemeral(client, channel, user, lines[0], blocks=blocks, **kwargs)
        else:
            await client.chat_postEphemeral(
                channel=channel, user=user, text=lines[0], blocks=blocks, **kwargs
            )
            sent = True
    except Exception as exc:  # noqa: BLE001
        logger.info("ping police: ephemeral warning failed in %s: %s", channel, error_code(exc))
        sent = False
    if not sent and recorded:
        with suppress(Exception):
            db.forget_ping_warnings(channel, place, user, recorded)
    return sent


# -------------------------------------------------------------- command

USAGE = (
    "*ping police* warns people privately while they type in a thread that pinged a "
    "user group, and reacts to replies that ping everyone again.\n"
    "• `/nugget pingpolice add @group [message]` - warn in threads that ping this group\n"
    "• `/nugget pingpolice add channel [message]` - warn anyone starting a new message here\n"
    "• `/nugget pingpolice off|on|remove <@group|channel>`\n"
    "• `/nugget pingpolice list` · `stats` · `all`\n"
    "• `/nugget pingpolice pause|resume` - owner/admin: turn it off or on everywhere\n"
    f"use `{COUNT}` in a message for the number of people it would notify."
)


def _allowed(user_id: str) -> bool:
    settings = runtime.settings
    return user_id == settings.owner_user_id or settings.can_moderate(user_id)


def _can_switch(user_id: str) -> bool:
    settings = runtime.settings
    return user_id == settings.owner_user_id or settings.is_admin(user_id)


async def _group_list() -> list[dict[str, Any]]:
    global _groups
    now = time.monotonic()
    if _groups and now - _groups[0] < GROUP_LIST_TTL:
        return _groups[1]
    if runtime.user_client is None:
        return []
    try:
        response = await runtime.user_client.usergroups_list(include_disabled=True)
        groups = list(response.get("usergroups") or [])
    except Exception as exc:  # noqa: BLE001
        logger.info("ping police: usergroups_list failed: %s", error_code(exc))
        return _groups[1] if _groups else []
    _groups = (now, groups)
    return groups


def _group_active(group: dict[str, Any]) -> bool:
    return not group.get("date_delete")


async def resolve_target(
    token: str, *, known: frozenset[str] = frozenset(), active_only: bool = True
) -> str | None:
    """Turn `channel`, `<!subteam^S123|@x>`, `S123` or `@handle` into a rule target.

    ``known`` holds targets that already have a rule here: those resolve even
    if the group was disabled since, so its rule can still be turned off or
    removed. ``active_only`` rejects disabled groups for new rules.
    """
    token = (token or "").strip()
    if not token:
        return None
    if token.lower() in {"channel", "#channel", "here"}:
        return CHANNEL_TARGET
    match = SUBTEAM_RE.fullmatch(token)
    if match:
        token = match.group(1)
    else:
        # subteam ids are uppercase; normalize a bare id so case can't mismatch
        candidate = token.upper()
        if _GROUP_ID_RE.match(candidate):
            token = candidate
    if token in known and not active_only:
        return token
    groups = await _group_list()

    def usable(group: dict[str, Any]) -> bool:
        return not active_only or _group_active(group)

    if _GROUP_ID_RE.match(token):
        if not groups:
            # The lookup failed: trust a well-formed id rather than block staff.
            return token
        found = next((group for group in groups if group.get("id") == token), None)
        return token if found is not None and usable(found) else None
    handle = token.lstrip("@").lower()
    for group in groups:
        if str(group.get("handle") or "").lower() == handle and usable(group):
            return str(group.get("id") or "") or None
    return None


async def _setup_notes(channel: str) -> list[str]:
    """Why warnings might not fire in this channel yet."""
    notes: list[str] = []
    if runtime.user_gateway is None:
        notes.append(
            "boi isn't connected, so i can't see anyone typing. i'll still react and warn people once they reply."
        )
    checks = (("the bot", runtime.client), ("boi", runtime.user_client))
    for name, client in checks:
        if client is None:
            continue
        try:
            response = await client.conversations_info(channel=channel)
            if not (response.get("channel") or {}).get("is_member"):
                notes.append(f"{name} isn't in this channel yet, so warnings can't fire here. invite it first.")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"couldn't check whether {name} is in this channel ({error_code(exc)}).")
    return notes


def _format_rule(rule: dict[str, Any]) -> str:
    state = "on" if rule.get("enabled") else "off"
    message = (rule.get("message") or "").strip()
    body = message[:120] if message else "default message"
    return f"• {_target_label(str(rule['target']))} · {state} · {body}"


async def cmd_pingpolice(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel = command.get("channel_id") or user_id
    db = runtime.db

    async def say(text: str) -> None:
        await post_ephemeral(client, channel, user_id, text)

    if not _allowed(user_id):
        await say("only the owner, admins and moderators can set up ping police.")
        return
    if db is None:
        await say("the database isn't ready.")
        return

    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = action.lower()
    rest = rest.strip()

    if action in {"help", "?"}:
        await say(USAGE)
        return

    if action in {"pause", "resume"}:
        if not _can_switch(user_id):
            await say("only the owner and admins can turn ping police on or off everywhere.")
            return
        db.kv_set(ENABLED_KEY, "false" if action == "pause" else "true")
        await say(
            "ping police is paused everywhere." if action == "pause" else "ping police is back on."
        )
        return

    if action == "all":
        rules = db.ping_rules()
        if not rules:
            await say("no channel has ping police rules yet.\n" + USAGE)
            return
        lines = [f"*ping police · {len(rules)} rules*" + ("" if enabled(db) else " · paused")]
        lines += [f"<#{rule['channel_id']}> {_format_rule(rule)[2:]}" for rule in rules]
        await say("\n".join(lines))
        return

    if action == "stats":
        scope = None if rest.lower() == "all" or not _is_channel(channel) else channel
        rows = db.ping_warning_stats(scope, days=30)
        if not rows:
            await say("no warnings in the last 30 days.")
            return
        lines = ["*ping police · last 30 days*"]
        for row in rows:
            where = f"<#{row['channel_id']}> " if scope is None else ""
            lines.append(
                f"• {where}{_target_label(str(row['target']))}: warned {row['warned']}, "
                f"posted anyway {row['ignored'] or 0}"
            )
        await say("\n".join(lines))
        return

    if not _is_channel(channel):
        await say("run this in the channel you want to set up.\n" + USAGE)
        return

    if action in {"", "list", "show", "status"}:
        rules = db.ping_rules(channel)
        if not rules:
            await say("no ping police rules in this channel yet.\n" + USAGE)
            return
        header = f"*ping police here · {len(rules)} rules*" + ("" if enabled(db) else " · paused everywhere")
        await say("\n".join([header, *(_format_rule(rule) for rule in rules)]))
        return

    token, _, message = rest.partition(" ")
    adding = action in {"add", "set", "edit"}
    known = frozenset(str(rule["target"]) for rule in db.ping_rules(channel))
    target = (
        await resolve_target(token, known=known, active_only=adding) if token else None
    )

    if adding:
        if not token:
            await say("use `/nugget pingpolice add @group [message]` or `add channel [message]`.")
            return
        if target is None:
            await say(f"couldn't find a user group called `{inline_code(str(token))}`.")
            return
        message = message.strip()
        if len(message) > MAX_MESSAGE:
            await say(f"that message is longer than {MAX_MESSAGE} characters.")
            return
        created = db.set_ping_rule(channel, target, message or None, created_by=user_id)
        _clear_rules()
        verb = "added" if created else "updated"
        reply = [f"{verb} a rule for {_target_label(target)}."]
        reply += await _setup_notes(channel)
        await say("\n".join(reply))
        return

    if action in {"off", "on", "enable", "disable"}:
        if target is None:
            await say(f"use `/nugget pingpolice {action} <@group|channel>`.")
            return
        turn_on = action in {"on", "enable"}
        if db.set_ping_rule_enabled(channel, target, turn_on):
            _clear_rules()
            await say(f"{_target_label(target)} is {'on' if turn_on else 'off'} here.")
        else:
            await say(f"there's no rule for {_target_label(target)} here.")
        return

    if action in {"remove", "rm", "delete"}:
        if target is None:
            await say("use `/nugget pingpolice remove <@group|channel>`.")
            return
        if db.delete_ping_rule(channel, target):
            _clear_rules()
            await say(f"removed the rule for {_target_label(target)}.")
        else:
            await say(f"there's no rule for {_target_label(target)} here.")
        return

    await say(USAGE)


__all__ = [
    "CHANNEL_TARGET",
    "cmd_pingpolice",
    "covers",
    "enabled",
    "mentioned_groups",
    "note_message",
    "on_message",
    "on_typing",
    "recently_warned",
    "render_warning",
    "resolve_target",
]
