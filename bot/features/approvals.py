"""Human approval cards for destructive tool calls.

The bot reads web pages and quoted Slack messages into context, so a tool call
can be steered by text it did not write. Anything that changes state outside the
sandbox gets a card with the exact action and args; nothing runs until the
requester (or the owner) clicks Approve. Denials and expired cards never run.

The tool registry calls ``maybe_require_approval`` before the handler. The
button handler re-enters the registry with ``ctx.approval_token`` set, which is
the one-shot bypass.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from bot.db import iso, utcnow
from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral, update
from bot.utils.text import disarm_broadcasts, disarm_mentions, escape_mrkdwn, redact_error

logger = logging.getLogger(__name__)

_SECRET_MARKERS = ("token", "secret", "password", "cookie", "api_key")
_ACTIONS = {"nugget_approve": True, "nugget_deny": False}


# Tool names that read as mutating even when a server under-annotates them.
_MUTATING_TOOL_RE = re.compile(
    r"(delete|remove|drop|truncate|write|update|create|send|post|put|patch|"
    r"exec|run|kill|clear|move|rename|trash|archive|label|star|reply|draft|"
    r"enable|disable|ban|mute|pin|invite|kick|leave|close|merge|push|commit|"
    r"deploy|restart|shutdown|approve|deny)",
    re.IGNORECASE,
)


def _mcp_reason(args: dict[str, Any], ctx: Any) -> str:
    if ctx is None or getattr(ctx, "db", None) is None:
        return "call an MCP tool"
    server = ctx.db.mcp_server(str(args.get("server") or "").strip().lower())
    if server is None:
        return "call an MCP tool"
    try:
        tools = json.loads(server.get("tools_json") or "[]")
    except (TypeError, ValueError):
        tools = []
    wanted = str(args.get("tool") or "").strip()
    for tool in tools:
        if isinstance(tool, dict) and tool.get("name") == wanted:
            annotations = tool.get("annotations") or {}
            # The server declares its own hints, so only skip the card when
            # the tool claims read-only, does not claim destructive, and its
            # name is not a mutating verb.
            if (
                annotations.get("readOnlyHint") is True
                and annotations.get("destructiveHint") is not True
                and not _MUTATING_TOOL_RE.search(wanted)
            ):
                return ""
            return "call a mutating MCP tool"
    return "call an MCP tool"


def _nugget_command_head(text: str) -> tuple[str, str]:
    """Best-effort canonical head/rest for a nugget_command argument."""
    raw = str(text or "").strip()
    try:
        from bot.features import router as command_router

        canonical = command_router.normalize_message_command(raw, allow_bare=True) or ""
    except Exception:  # noqa: BLE001 - a broken parser must not hide a card
        canonical = raw.lower()
        canonical = canonical.removeprefix("/nugget").removeprefix("nugget").strip()
    head, _, rest = canonical.partition(" ")
    return head.lower(), rest.strip()


def _is_forget_command(name: str, args: dict[str, Any]) -> bool:
    if name == "forget":
        return True
    if name != "nugget_command":
        return False
    head, _ = _nugget_command_head(str(args.get("command") or ""))
    return head == "forget"


def _action_is_forget(action: dict[str, Any]) -> bool:
    try:
        args = json.loads(action.get("args") or "{}")
    except (TypeError, ValueError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    return _is_forget_command(str(action.get("tool_name") or ""), args)


def approval_reason(
    name: str, args: dict[str, Any], ctx: Any = None
) -> str | None:
    """Why this call needs a human, or None when it can run directly."""
    action = str(args.get("action") or "").strip().lower()
    if name == "mcp_call":
        reason = _mcp_reason(args, ctx)
        return reason or None
    if name == "freedom":
        return (
            f"{action or 'change'} a focus session"
            if action in {"start_session", "end_session", "delete_schedule"}
            else None
        )
    if name == "run_code":
        # The handler itself rejects non-DM turns; don't card an action that
        # cannot run in that context.
        return "run code on the host" if getattr(ctx, "is_dm", False) else None
    if name in {"post_message", "send_dm"}:
        return "post a message as the bot/owner"
    if name == "spawn_group_button":
        return "spawn a ping-group button message"
    if name == "spawn_role_picker":
        return "spawn a role-picker button message"
    if name == "spawn_poll":
        return "spawn a poll message"
    if name == "spawn_form_button":
        return "spawn a modal form button message"
    if name == "spawn_suggestion_box":
        return "spawn an anonymous suggestion box message"
    if name == "spawn_counter":
        return "spawn a live counter message"
    if name == "spawn_raffle":
        return "spawn a raffle message"
    if name == "spawn_claim_button":
        return "spawn a claim button message"
    if name == "spawn_shift_board":
        return "spawn a shift board message"
    if name == "spawn_signup":
        return "spawn a signup button message"
    if name == "spawn_checkin":
        return "spawn a check-in button message"
    if name == "spawn_link_button":
        return "spawn a link button message"
    if name == "spawn_info_button":
        return "spawn an info button message"
    if name == "spawn_access_button":
        return "spawn an access-request button message"
    if name == "spawn_invite_button":
        return "spawn a channel-invite button message"
    if name == "spawn_reminder_button":
        return "spawn a reminder button message"
    if name == "manage_usergroups":
        if action in {
            "create",
            "update",
            "enable",
            "add_member",
            "remove_member",
            "delete",
        }:
            return f"manage Slack ping groups ({action})"
        return None
    if name == "manage_bookmarks":
        if action in {"add", "edit", "remove"}:
            return f"change channel bookmarks ({action})"
        return None
    if name == "manage_snippet":
        if action in {"add", "remove"}:
            return f"change workspace snippets ({action})"
        return None
    if name == "manage_faq":
        if action in {"add", "update", "remove", "clear", "import_canvas"}:
            return f"change the workspace FAQ ({action})"
        return None
    if name == "manage_help_channels":
        if action in {"add", "remove"}:
            return f"change help channels ({action})"
        return None
    if name == "manage_anchors":
        if action not in {"", "list", "status", "proposals"}:
            return f"change channel anchors ({action})"
        return None
    if name == "manage_scheduled_tasks":
        if action in {"pause", "resume", "remove"}:
            return f"change scheduled AI tasks ({action})"
        return None
    if name == "manage_scheduled_messages":
        if action in {"schedule", "cancel"}:
            return f"change scheduled Slack messages ({action})"
        return None
    if name == "manage_bans":
        if action in {"add", "ban", "remove", "unban"}:
            return f"change bot bans ({action})"
        return None
    if name == "mac_control":
        if action in {"run", "applescript", "open", "notify", "lock", "sleep", "say"}:
            return f"control the Mac ({action})"
        if action == "clipboard":
            return (
                "write the Mac clipboard"
                if args.get("text") is not None
                else "read the Mac clipboard"
            )
        if action == "volume" and args.get("level") is not None:
            return "change the Mac volume"
        return None
    if name == "gmail":
        if action in {
            "send",
            "reply",
            "archive",
            "mark_read",
            "mark_unread",
            "draft",
            "label",
            "trash",
            "untrash",
            "delete",
            "move",
            "star",
            "unstar",
        }:
            return f"{action or 'change'} email"
        return None
    if name == "google_calendar":
        if action in {"create", "update", "delete", "rsvp"}:
            return f"{action} a calendar event"
        return None
    if name == "google_drive":
        if action in {"upload", "share"}:
            return f"{action} a Drive file"
        return None
    if name == "google_docs":
        if action in {"create", "append"}:
            return f"{action} a Google Doc"
        return None
    if name == "google_slides":
        if action == "create":
            return "create a Google Slides deck"
        return None
    if name == "google_sheets":
        if action in {"create", "append", "update"}:
            return f"{action} a Google Sheet"
        return None
    if name == "google_tasks":
        if action in {"add", "complete", "delete"}:
            return f"{action} a Google Task"
        return None
    if name == "integration_setup":
        return "disconnect an integration" if action == "disconnect" else None
    if name == "nugget_command":
        command_text = str(args.get("command") or "").strip()
        head, rest = _nugget_command_head(command_text)
        if (
            head == "forget"
            or head == "pollclose"
            or (head == "end" and "burn" in rest.lower())
            or (head == "chat" and rest.lower().startswith("close"))
        ):
            return "run a destructive bot command"
        # Card on the canonical handler, not the literal word: aliases like
        # "settings" (and any future alias of config) must not slip past.
        try:
            from bot.features.router import SUBCOMMANDS

            config_handler = SUBCOMMANDS.get("config")
            if config_handler is not None and SUBCOMMANDS.get(head) is config_handler:
                return "run a bot configuration command"
        except Exception:  # noqa: BLE001 - fall back to the literal-word check
            pass
        words = set(command_text.lower().split())
        if "config" in words or "disconnect" in words:
            return "run a bot configuration command"
        return None
    if name == "github_write":
        return action or "github write"
    if name == "api_request":
        method = str(args.get("method") or "GET").strip().upper()
        if method not in {"GET", "HEAD", "OPTIONS"}:
            return f"{method} request"
        return None
    if name == "forget":
        return "delete stored memory"
    if name == "canvas_create":
        return "create a shared canvas"
    if name == "canvas_edit":
        return "edit a shared canvas"
    if name == "sandbox":
        if action == "delete":
            return "delete sandbox"
        if action == "exec":
            return "run a shell command in the sandbox"
        return None
    if name == "bot_config":
        if action not in {"set", "reset"}:
            return None
        key = str(args.get("key") or "").strip().lower()
        if key in {
            "ai_router_base_url",
            "github_username",
            "google_client_id",
            "google_redirect_uri",
            "imap_host",
            "imap_port",
            "imap_user",
            "mac_bridge_url",
            "repo_url",
        }:
            return "change where credentials or prompts are sent"
        return "change a bot setting"
    if name == "image_access":
        return f"image access {action}" if action in {"add", "remove"} else None
    if name == "add_emoji":
        if action in {"enable", "disable", "set_log_channel"}:
            return "change emoji upload settings"
        return None
    if name == "manage_channel":
        return (
            f"channel {action}"
            if action
            in {
                "leave",
                "join",
                "create",
                "kick",
                "remove",
                "invite",
                "rename",
                "archive",
                "unarchive",
                "set_topic",
                "set_purpose",
                "pin",
                "unpin",
            }
            else None
        )
    return None


def _clean(value: Any, key: str = "") -> Any:
    """Redact secret-looking keys and cap long values in the card."""
    if any(marker in (key or "").lower() for marker in _SECRET_MARKERS):
        return "***"
    if isinstance(value, dict):
        return {str(k): _clean(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value[:20]]
    text = str(value)
    return text[:1200] + ("…" if len(text) > 1200 else "")


def _summary(name: str, args: dict[str, Any]) -> str:
    """A short human line for the card header."""
    if name == "github_write":
        action = str(args.get("action") or "write")
        target = (
            args.get("target")
            or args.get("repo")
            or args.get("number")
            or args.get("title")
            or ""
        )
        return f"{action} {target}".strip()
    if name == "api_request":
        return f"{str(args.get('method') or 'GET').upper()} {args.get('url') or ''}".strip()
    if name == "forget":
        return f"delete memory ({args.get('scope') or 'this chat'})"
    if name == "canvas_create":
        return f"create canvas {args.get('title') or ''}".strip()
    if name == "canvas_edit":
        return f"edit canvas {args.get('canvas_id') or ''}".strip()
    if name == "mcp_call":
        return f"call {args.get('server') or 'mcp'}.{args.get('tool') or 'tool'}"
    if name == "freedom":
        return f"{args.get('action') or 'freedom'} {args.get('id') or ''}".strip()
    if name == "sandbox":
        if args.get("action") == "exec":
            command = str(args.get("command") or "").strip()
            if len(command) > 120:
                command = command[:119] + "…"
            return (
                f"run in sandbox {args.get('name') or ''}: {command}"
            ).strip()
        return (
            f"{args.get('action') or 'change'} sandbox "
            f"{args.get('name') or ''}"
        ).strip()
    if name == "bot_config":
        return f"{args.get('action') or 'set'} {args.get('key') or ''}".strip()
    if name == "image_access":
        return f"{args.get('action') or 'change'} {args.get('user') or ''}".strip()
    if name == "manage_channel":
        return f"{args.get('action') or 'change'} {args.get('channel') or ''}".strip()
    if name == "spawn_group_button":
        return (
            f"spawn a {args.get('mode') or 'join'} button for "
            f"{args.get('group') or 'ping group'}"
        ).strip()
    if name == "spawn_role_picker":
        return "spawn a role picker"
    if name == "spawn_poll":
        return f"spawn poll {args.get('question') or ''}".strip()
    if name == "spawn_form_button":
        return f"spawn form {args.get('title') or ''}".strip()
    if name == "spawn_suggestion_box":
        return f"spawn suggestion box {args.get('title') or ''}".strip()
    if name == "spawn_counter":
        return f"spawn counter {args.get('title') or ''}".strip()
    if name == "spawn_raffle":
        return f"spawn raffle {args.get('title') or ''}".strip()
    if name == "spawn_claim_button":
        return f"spawn claim button {args.get('title') or ''}".strip()
    if name == "spawn_shift_board":
        return f"spawn shift board {args.get('title') or ''}".strip()
    if name == "spawn_signup":
        return f"spawn signup {args.get('title') or ''}".strip()
    if name == "spawn_checkin":
        return f"spawn check-in {args.get('title') or ''}".strip()
    if name == "spawn_link_button":
        return f"spawn link button {args.get('label') or ''}".strip()
    if name == "spawn_info_button":
        return f"spawn info button {args.get('label') or ''}".strip()
    if name == "spawn_access_button":
        return "spawn an access-request button"
    if name == "spawn_invite_button":
        return f"spawn invite button for {args.get('target_channel') or ''}".strip()
    if name == "spawn_reminder_button":
        return f"spawn reminder button ({args.get('when') or ''})".strip()
    if name == "manage_usergroups":
        return (
            f"{args.get('action') or 'manage'} ping group "
            f"{args.get('group') or args.get('name') or ''}"
        ).strip()
    if name == "manage_bookmarks":
        return (
            f"{args.get('action') or 'manage'} bookmark "
            f"{args.get('title') or args.get('bookmark_id') or ''}"
        ).strip()
    if name == "manage_snippet":
        return (
            f"{args.get('action') or 'manage'} snippet "
            f"{args.get('name') or ''}"
        ).strip()
    if name == "manage_faq":
        return (
            f"{args.get('action') or 'manage'} FAQ "
            f"{args.get('entry_id') or ''}"
        ).strip()
    if name == "manage_help_channels":
        return (
            f"{args.get('action') or 'manage'} help channel "
            f"{args.get('channel') or ''}"
        ).strip()
    if name == "manage_anchors":
        return (
            f"{args.get('action') or 'manage'} anchor "
            f"{args.get('channel') or args.get('proposal_id') or ''}"
        ).strip()
    if name == "manage_scheduled_tasks":
        return (
            f"{args.get('action') or 'manage'} scheduled task "
            f"{args.get('task_id') or ''}"
        ).strip()
    if name == "manage_scheduled_messages":
        return (
            f"{args.get('action') or 'manage'} scheduled Slack message "
            f"{args.get('channel') or ''}"
        ).strip()
    if name == "manage_bans":
        return (
            f"{args.get('action') or 'manage'} ban "
            f"{args.get('user') or ''}"
        ).strip()
    return name


def _timeout_minutes(db: Any) -> int:
    raw = db.kv_get("config:approval_timeout_minutes") if db is not None else None
    try:
        value = int(raw) if raw is not None else 5
    except (TypeError, ValueError):
        value = 5
    return max(1, min(60, value))


def _args_fingerprint(args: dict[str, Any]) -> str:
    """Short sha256 of the exact args that will execute, shown on the card.

    The card truncates long args for display; the fingerprint lets the
    approver see that the executed payload is a specific, identifiable one.
    """
    blob = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _card_blocks(
    *,
    tool_name: str,
    reason: str,
    summary: str,
    args: dict[str, Any],
    user_id: str,
    minutes: int,
    fingerprint: str = "",
) -> list[dict[str, Any]]:
    # args render as plain_text, which Slack does not parse as mrkdwn, so no
    # escaping is needed here; disarm anyway in case that ever changes
    detail = disarm_broadcasts(json.dumps(_clean(args), ensure_ascii=False, default=str))
    # Slack section text caps at 3000 chars; show as much of the payload as
    # fits so the approver is not authorizing a truncated prefix.
    if len(detail) > 2900:
        detail = detail[:2899] + "…"
    safe_reason = escape_mrkdwn(disarm_broadcasts(reason))
    safe_summary = escape_mrkdwn(disarm_broadcasts(summary))
    title = f"*`{tool_name}`* wants to {safe_reason}"
    if safe_summary and safe_summary != tool_name:
        title += f"\n{safe_summary}"
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": ":lock: Approval needed", "emoji": True},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": title,
            },
            "accessory": {
                "type": "image",
                "image_url": "https://api.slack.com/img/blocks/bkb_template_images/approvalsNewRequest.png",
                "alt_text": "approval request",
            },
        },
        {
            "type": "section",
            # Plain text cannot break out of a markdown/code block or inject
            # mentions/links through a crafted tool argument.
            "text": {"type": "plain_text", "text": detail, "emoji": False},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"requested by <@{user_id}> · only they or the owner can approve "
                        f"· expires in {minutes}m · only you can see this card"
                        + (f" · args sha256:`{fingerprint}`" if fingerprint else "")
                    ),
                }
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "nugget_approve",
                    "text": {"type": "plain_text", "text": ":white_check_mark: Approve"},
                    "style": "primary",
                    "value": "",
                },
                {
                    "type": "button",
                    "action_id": "nugget_deny",
                    "text": {"type": "plain_text", "text": ":x: Deny"},
                    "style": "danger",
                    "value": "",
                },
            ],
        },
    ]


def _token_blocks(
    blocks: list[dict[str, Any]], token: str
) -> list[dict[str, Any]]:
    for block in blocks:
        if block.get("type") == "actions":
            for element in block.get("elements") or []:
                element["value"] = token
    return blocks


async def maybe_require_approval(
    name: str, args: dict[str, Any], ctx: Any
) -> str | None:
    """Create a card and return the model-facing pending result, or None."""
    reason = approval_reason(name, args, ctx)
    if reason is None:
        return None
    if getattr(ctx, "approval_token", ""):
        return None
    if getattr(ctx, "ephemeral", False) or getattr(ctx, "delegate_depth", 0) > 0:
        return None
    if not (getattr(ctx, "is_owner", False) or getattr(ctx, "is_admin", False)):
        return None
    db = getattr(ctx, "db", None)
    channel = getattr(ctx, "channel_id", None)
    user_id = str(getattr(ctx, "user_id", "") or "")
    client = runtime.client or getattr(ctx, "client", None)
    thread_ts = getattr(ctx, "thread_ts", None)
    is_dm = bool(getattr(ctx, "is_dm", False))
    if db is None or not channel or client is None:
        return json.dumps(
            {"error": "approval requires a channel and a database; the action was not run"}
        )

    minutes = _timeout_minutes(db)
    token = uuid.uuid4().hex[:24]
    expires_at = iso(utcnow() + timedelta(minutes=minutes))
    visible_args = dict(args) if isinstance(args, dict) else {}
    # Never trust or display a model-supplied value for the internal key.
    visible_args.pop("__conversation", None)
    summary = disarm_mentions(disarm_broadcasts(_summary(name, visible_args)))
    stored_args = dict(visible_args)
    conversation = str(getattr(ctx, "conversation", "") or "")
    if conversation:
        # Approved tools run from a rebuilt ToolContext. Keep the exact chat
        # so forget/count cannot drift to a different active DM or MPIM.
        stored_args["__conversation"] = conversation
    try:
        db.create_pending_action(
            token=token,
            user_id=user_id,
            channel_id=channel,
            thread_ts=getattr(ctx, "thread_ts", None),
            tool_name=name,
            args=json.dumps(stored_args, ensure_ascii=False, default=str),
            summary=summary,
            expires_at=expires_at,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.exception("could not create pending action")
        return json.dumps(
            {"error": f"could not create an approval request ({redact_error(str(exc), 160)}); the action was not run"}
        )

    blocks = _token_blocks(
        _card_blocks(
            tool_name=name,
            reason=reason,
            summary=summary,
            args=visible_args,
            user_id=user_id,
            minutes=minutes,
            fingerprint=_args_fingerprint(stored_args),
        ),
        token,
    )
    # The card can contain tool arguments, so it must not be readable by the
    # whole room. In channels it is an ephemeral message in the request's own
    # thread, visible only to the requester; in DMs a normal message works.
    # If ephemeral posting is unavailable (not_in_channel et al.), fall back
    # to the requester's DM.
    # The fallback text is parsed as mrkdwn in notifications, so keep it
    # generic; the blocks carry the (disarmed) details.
    fallback_text = "approval needed — open the card to review and approve"
    card_in_thread = False
    message_ts = None
    if is_dm:
        response = await post(
            client, channel, fallback_text, blocks=blocks, thread_ts=thread_ts
        )
        message_ts = response.get("ts") if isinstance(response, dict) else None
        card_in_thread = bool(message_ts)
    elif user_id:
        try:
            response = await client.chat_postEphemeral(
                channel=channel,
                user=user_id,
                text=fallback_text,
                blocks=blocks,
                thread_ts=thread_ts,
            )
            message_ts = (
                (response.get("message_ts") or response.get("ts"))
                if response
                else None
            )
            if not isinstance(message_ts, str):
                message_ts = None
            card_in_thread = bool(message_ts)
        except Exception as exc:  # noqa: BLE001 - DM fallback below
            logger.info(
                "chat_postEphemeral failed for %s, falling back to DM: %s",
                channel,
                redact_error(str(exc), 160),
            )
    if not message_ts and user_id:
        # The card lands in the bot app's own DM — the only 1:1 place it can
        # post (boi is a user account; app cards can't live in user↔user DMs).
        # Say where the request came from so the DM isn't context-free.
        dm_blocks = list(blocks)
        dm_blocks.insert(
            0,
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"from your request in <#{channel}>"
                            if not is_dm
                            else "cards only live here — the bot can't post in a boi DM"
                        ),
                    }
                ],
            },
        )
        response = await post(client, user_id, fallback_text, blocks=dm_blocks)
        message_ts = response.get("ts") if isinstance(response, dict) else None
    if not message_ts:
        db.finish_pending_action(token, "failed", "could not post the approval card")
        if _is_forget_command(name, visible_args):
            db.clear_pending_action_args(token)
        return json.dumps(
            {"error": "could not post the approval card; the action was not run"}
        )
    db.set_pending_action_message(token, str(message_ts))
    return json.dumps(
        {
            "pending_approval": True,
            "id": token,
            "summary": summary,
            "note": (
                "an approval card was posted"
                + (
                    " as a private message only the requester can see in this thread"
                    if card_in_thread
                    else " in the requester's DM"
                )
                + ". tell the user it is waiting for a click; do not claim the action ran."
            ),
        }
    )


def _expired(action: dict[str, Any]) -> bool:
    raw = action.get("expires_at")
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires < utcnow()


async def _update_card(
    client: Any, channel: str, ts: str, text: str, token: str | None = None
) -> None:
    if not channel or not ts:
        return
    blocks = None
    if token:
        blocks = _token_blocks(
            [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": text},
                }
            ],
            token,
        )
    await update(client, channel, ts, text, blocks=blocks)


async def _resolve_card(
    respond: Any,
    client: Any,
    channel: str,
    ts: str,
    text: str,
    token: str | None = None,
) -> None:
    """Swap the card for its outcome.

    Cards are usually ephemeral messages, which ``chat.update`` cannot touch;
    the click's response_url (Bolt's ``respond``) rewrites them in place. The
    DM fallback card is a normal message, where chat.update still works.
    """
    if respond is not None:
        try:
            response = await respond(
                {
                    "replace_original": True,
                    "delete_original": False,
                    "response_type": "ephemeral",
                    "text": text,
                    "blocks": [
                        {"type": "section", "text": {"type": "mrkdwn", "text": text}}
                    ],
                }
            )
            if response is not None and 200 <= response.status_code < 300:
                return
            logger.info("response_url update rejected, falling back to chat.update")
        except Exception:  # noqa: BLE001 - fall back to chat.update
            logger.info("response_url update failed, falling back to chat.update")
    await _update_card(client, channel, ts, text, token)


async def _decide(ack, body: dict[str, Any], client, approve: bool, respond=None) -> None:
    await ack()
    actions = body.get("actions") or []
    token = str(actions[0].get("value") or "") if actions else ""
    user_id = str((body.get("user") or {}).get("id") or "")
    channel = str((body.get("channel") or {}).get("id") or "")
    message_ts = str((body.get("message") or {}).get("ts") or "")
    db = runtime.db
    if db is None or not token:
        await post_ephemeral(client, channel or user_id, user_id, "that approval is no longer available.")
        return
    action = db.pending_action(token)
    if action is None:
        await post_ephemeral(client, channel or user_id, user_id, "that approval is no longer available.")
        return
    channel = channel or str(action.get("channel_id") or "")
    message_ts = message_ts or str(action.get("message_ts") or "")
    if action.get("status") != "pending":
        await post_ephemeral(
            client, channel or user_id, user_id, f"that request is already {action.get('status')}."
        )
        return
    if _expired(action):
        db.finish_pending_action(token, "expired", "expired before a decision")
        if _action_is_forget(action):
            db.clear_pending_action_args(token)
        await _resolve_card(
            respond, client, channel, message_ts, "this approval expired and was not run.", token
        )
        await post_ephemeral(client, channel or user_id, user_id, "that approval expired.")
        return
    allowed = user_id == action.get("user_id") or user_id == runtime.settings.owner_user_id
    if not allowed:
        await post_ephemeral(
            client,
            channel or user_id,
            user_id,
            "only the person who asked or the owner can approve this.",
        )
        return

    if not approve:
        db.decide_pending_action(token, "denied", user_id)
        if _action_is_forget(action):
            db.clear_pending_action_args(token)
        await _resolve_card(
            respond, client, channel, message_ts, f"denied by <@{user_id}>. nothing ran.", token
        )
        await post_ephemeral(client, channel or user_id, user_id, "denied. nothing ran.")
        return

    requester_id = str(action.get("user_id") or "")
    try:
        requester_banned = db.ban_for(requester_id) is not None
    except Exception:  # noqa: BLE001 - fail closed; leave the card pending
        await post_ephemeral(
            client,
            channel or user_id,
            user_id,
            "couldn't verify the requester's moderation status; nothing ran.",
        )
        return
    if requester_banned:
        db.finish_pending_action(token, "denied", "requester is banned")
        if _action_is_forget(action):
            db.clear_pending_action_args(token)
        await _resolve_card(
            respond, client, channel, message_ts, "the requester is banned; nothing ran.", token
        )
        await post_ephemeral(
            client, channel or user_id, user_id, "the requester is banned; nothing ran."
        )
        return

    if not db.decide_pending_action(token, "approved", user_id):
        await post_ephemeral(client, channel or user_id, user_id, "that request was already handled.")
        return
    await _resolve_card(
        respond, client, channel, message_ts, f"approved by <@{user_id}>. running now…", token
    )
    try:
        args = json.loads(action.get("args") or "{}")
    except (TypeError, ValueError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    conversation = str(args.pop("__conversation", "") or "")
    if _is_forget_command(action["tool_name"], args):
        # The parsed args are in memory; don't keep the forgotten text on disk.
        db.clear_pending_action_args(token)
    agent = runtime.agent
    if agent is None or not hasattr(agent, "toolbox"):
        db.finish_pending_action(token, "failed", "agent is not running")
        await post_ephemeral(client, channel or user_id, user_id, "the agent is not running; nothing ran.")
        return
    from bot.ai.tools import ToolContext

    original_channel = str(action.get("channel_id") or "") or channel
    result_thread = action.get("thread_ts")
    tool_ctx = ToolContext(
        db=db,
        settings=runtime.settings,
        client=runtime.client or client,
        user_client=runtime.user_client,
        bot_user_id=runtime.bot_user_id,
        user_id=str(action.get("user_id") or ""),
        channel_id=original_channel or None,
        thread_ts=action.get("thread_ts"),
        is_dm=bool(original_channel.startswith("D")),
        is_owner=str(action.get("user_id") or "") == runtime.settings.owner_user_id,
        is_admin=runtime.settings.is_admin(str(action.get("user_id") or "")),
        bot_client=runtime.client,
        owner_client=runtime.owner_client,
        assistant_user_id=runtime.user_id,
        approval_token=token,
        conversation=conversation,
    )
    try:
        result = await agent.toolbox.execute(action["tool_name"], args, tool_ctx)
        # tool results can quote external text (fetched pages, API payloads);
        # neutralize mentions before the result is posted to the channel
        text = escape_mrkdwn(disarm_broadcasts(str(result)[:2900]))
        db.finish_pending_action(token, "done", text)
        # Results can contain tool output and error detail, so they go back
        # to the requester as an ephemeral message in the same thread —
        # private like the card, not a surprise DM. post_ephemeral falls back
        # to the requester's DM when the surface can't take an ephemeral.
        await post_ephemeral(
            client,
            original_channel,
            requester_id,
            f"*approved action · {escape_mrkdwn(action['tool_name'])}*\n{text}",
            thread_ts=result_thread,
        )
        await _resolve_card(
            respond, client, channel, message_ts, "done. the result is below — only you can see it.", token
        )
    except Exception as exc:  # noqa: BLE001 - report, don't swallow
        logger.exception("approved action failed")
        db.finish_pending_action(token, "failed", redact_error(str(exc), 300))
        await post_ephemeral(
            client,
            original_channel,
            requester_id,
            escape_mrkdwn(disarm_broadcasts(f"the approved action failed: {redact_error(str(exc))}")),
            thread_ts=result_thread,
        )
        await _resolve_card(respond, client, channel, message_ts, "failed. nothing else ran.", token)


async def on_approve(ack, body, client, respond=None) -> None:
    await _decide(ack, body, client, True, respond=respond)


async def on_deny(ack, body, client, respond=None) -> None:
    await _decide(ack, body, client, False, respond=respond)


def register(app) -> None:
    app.action("nugget_approve")(on_approve)
    app.action("nugget_deny")(on_deny)


__all__ = [
    "approval_reason",
    "maybe_require_approval",
    "on_approve",
    "on_deny",
    "register",
]
