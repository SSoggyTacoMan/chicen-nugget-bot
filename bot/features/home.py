"""The App Home tab: a status surface plus settings and personal quick actions."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, time, timedelta
from typing import Any

from bot import integrations, message_stats
from bot.ai.budget import utc_day
from bot.ai.turns import registry
from bot.features.bans import is_banned
from bot.features.feedback import format_quality
from bot.features.stats import format_uptime
from bot.identity import assistant_name
from bot.reminders import confirmation_text, create_reminder, dm_target
from bot.runtime import runtime
from bot.slack_api import post, post_ephemeral
from bot.utils.timeparse import describe_recurrence, format_when, parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

# Checkboxes on Home write the same `config:` keys as `/nugget setup ai`.
BEHAVIOR_TOGGLES: tuple[tuple[str, str], ...] = (
    ("recaps", "daily recaps"),
    ("thread_followups", "unprompted thread replies"),
    ("ambient_ai", "ambient replies"),
    ("welcomer", "welcomer / onboarding"),
    ("personal_updates", "owner digest DMs"),
)

# Buttons reuse the `setup_open_*` handlers in bot/features/setup.py.
SETUP_BUTTONS: tuple[tuple[str, str], ...] = (
    ("ai", "AI & models"),
    ("welcome", "Welcome"),
    ("google", "Google"),
    ("github", "GitHub"),
    ("email", "Email"),
    ("voice", "Voice"),
    ("images", "Images"),
)

TASK_INPUT_BLOCK = "nugget_home_task_input"
TASK_INPUT_ACTION = "nugget_home_task_text"
TASK_ADD_ACTION = "nugget_home_task_add"
REMIND_INPUT_BLOCK = "nugget_home_remind_input"
REMIND_INPUT_ACTION = "nugget_home_remind_text"
REMIND_ADD_ACTION = "nugget_home_remind_add"


def _model(db: Any, settings: Any, key: str, default: str = "") -> str:
    override = db.kv_get(f"config:{key}") if db is not None else None
    return str(override or getattr(settings, key, default) or default)


def _short(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _flag(db: Any, key: str, default: bool = True) -> bool:
    raw = db.kv_get(f"config:{key}") if db is not None else None
    if raw is None:
        return default
    return str(raw).strip().lower() not in {"false", "0", "no", "off", "disabled"}


def _connection_lines(db: Any, settings: Any) -> str:
    google = integrations.google_credentials(db, settings)
    github = integrations.github_config(db, settings)
    email = integrations.imap_config(db, settings)
    mac = integrations.mac_config(db, settings)

    if (
        google.get("refresh_token")
        and google.get("client_id")
        and google.get("client_secret")
    ):
        google_state = "connected"
    elif google.get("access_token"):
        google_state = "temporary token"
    elif google.get("client_id") and google.get("client_secret"):
        google_state = "needs auth"
    else:
        google_state = "not set"

    if github.get("token") and github.get("username"):
        github_state = f"@{github['username']}"
    elif github.get("username"):
        github_state = f"@{github['username']} (public)"
    else:
        github_state = "not set"

    email_state = (
        "connected"
        if email.get("host") and email.get("user") and email.get("password")
        else "not set"
    )
    if mac.get("url"):
        mac_state = "bridge"
    elif sys.platform == "darwin":
        mac_state = "local"
    else:
        mac_state = "not set"
    boi_state = (
        f"connected as {assistant_name(settings, db)}"
        if runtime.user_client is not None
        else "not set"
    )

    return (
        f"• google: {google_state} · github: {github_state} · email: {email_state}\n"
        f"• mac: {mac_state} · boi: {boi_state}"
    )


def _behavior_blocks(db: Any) -> list[dict[str, Any]]:
    options = [
        {"text": {"type": "plain_text", "text": label}, "value": key}
        for key, label in BEHAVIOR_TOGGLES
    ]
    element: dict[str, Any] = {
        "type": "checkboxes",
        "action_id": "nugget_home_behavior",
        "options": options,
    }
    selected = [item for item in options if _flag(db, item["value"])]
    if selected:
        element["initial_options"] = selected
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*quick toggles* · check or uncheck, saves instantly",
            },
        },
        {"type": "actions", "elements": [element]},
    ]


def _setup_blocks(db: Any, settings: Any) -> list[dict[str, Any]]:
    buttons = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": label},
            "action_id": f"setup_open_{key}",
            "value": key,
        }
        for key, label in SETUP_BUTTONS
    ]
    buttons.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "More setup"},
            "action_id": "nugget_home_setup_more",
        }
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*setup*\n" + _connection_lines(db, settings),
            },
        }
    ]
    for index in range(0, len(buttons), 4):
        blocks.append({"type": "actions", "elements": buttons[index : index + 4]})
    return blocks


def _task_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    try:
        tasks = db.list_tasks(user_id)[:5]
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        return []
    if not tasks:
        return []
    options = [
        {
            "text": {"type": "plain_text", "text": _short(str(task.get("title") or "task"), 70)},
            "value": f"task:{task.get('id')}",
        }
        for task in tasks
        if task.get("id") is not None
    ]
    if not options:
        return []
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*open tasks* · check one to finish it"},
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "checkboxes",
                    "action_id": "nugget_home_tasks",
                    "options": options,
                }
            ],
        },
    ]


def _quick_add_blocks() -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*quick add*"},
        },
        {
            "type": "input",
            "block_id": TASK_INPUT_BLOCK,
            "dispatch_action": True,
            "optional": True,
            "label": {"type": "plain_text", "text": "add a task"},
            "element": {
                "type": "plain_text_input",
                "action_id": TASK_INPUT_ACTION,
                "dispatch_action_config": {
                    "trigger_actions_on": ["on_enter_pressed"],
                },
                "placeholder": {
                    "type": "plain_text",
                    "text": "what needs doing?",
                },
                "max_length": 300,
            },
        },
        {
            "type": "input",
            "block_id": REMIND_INPUT_BLOCK,
            "dispatch_action": True,
            "optional": True,
            "label": {"type": "plain_text", "text": "remind me"},
            "element": {
                "type": "plain_text_input",
                "action_id": REMIND_INPUT_ACTION,
                "dispatch_action_config": {
                    "trigger_actions_on": ["on_enter_pressed"],
                },
                "placeholder": {
                    "type": "plain_text",
                    "text": "10m stretch, tomorrow 09:00 standup",
                },
                "max_length": 300,
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": TASK_ADD_ACTION,
                    "text": {"type": "plain_text", "text": "Add task"},
                },
                {
                    "type": "button",
                    "action_id": REMIND_ADD_ACTION,
                    "text": {"type": "plain_text", "text": "Remind me"},
                },
            ],
        },
    ]


def _reminder_options(reminder_id: int) -> list[dict[str, Any]]:
    return [
        {
            "text": {"type": "plain_text", "text": "snooze 10 minutes"},
            "value": f"reminder:{reminder_id}:snooze:10",
        },
        {
            "text": {"type": "plain_text", "text": "snooze 1 hour"},
            "value": f"reminder:{reminder_id}:snooze:60",
        },
        {
            "text": {"type": "plain_text", "text": "snooze 3 hours"},
            "value": f"reminder:{reminder_id}:snooze:180",
        },
        {
            "text": {"type": "plain_text", "text": "tomorrow at 9:00"},
            "value": f"reminder:{reminder_id}:snooze:tomorrow",
        },
        {
            "text": {"type": "plain_text", "text": "cancel reminder"},
            "value": f"reminder:{reminder_id}:cancel",
        },
    ]


def _reminder_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    try:
        rows = db.list_reminders(user_id)[:3]
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        return []
    if not rows:
        return []

    tz = tzinfo()
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*reminders* · pick an action from the menu",
            },
        }
    ]
    for row in rows:
        reminder_id = row.get("id")
        if reminder_id is None:
            continue
        try:
            when = datetime.fromtimestamp(float(row.get("next_run") or 0), tz)
        except (TypeError, ValueError, OSError):
            continue
        recurrence = describe_recurrence(row.get("recurrence"))
        suffix = f" · {recurrence}" if row.get("recurrence") else ""
        label = (
            f"*#{reminder_id}* {_short(str(row.get('text') or 'reminder'), 60)}\n"
            f"{format_when(when, tz)}{suffix}"
        )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": label},
                "accessory": {
                    "type": "overflow",
                    "action_id": "nugget_home_reminder",
                    "options": _reminder_options(int(reminder_id)),
                },
            }
        )
    return blocks if len(blocks) > 1 else []


def _mute_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    option = {
        "text": {"type": "plain_text", "text": "mute me"},
        "value": "mute",
    }
    element: dict[str, Any] = {
        "type": "checkboxes",
        "action_id": "nugget_home_mute",
        "options": [option],
    }
    try:
        muted = db.is_opted_out(user_id)
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        muted = False
    if muted:
        element["initial_options"] = [option]
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*quiet mode* · i won't reply to you until this is unchecked",
            },
        },
        {"type": "actions", "elements": [element]},
    ]


def _status_line(db: Any, settings: Any) -> str:
    bot_model = _model(db, settings, "ai_model", "not set")
    boi_model = _model(db, settings, "ai_assistant_model", "not set")
    code_model = _model(db, settings, "ai_code_model", "not set")
    return (
        f"• bot `{bot_model}` · boi `{boi_model}` · code `{code_model}`\n"
        f"• ai {'on' if getattr(settings, 'ai_enabled', False) else 'off'} · "
        f"up {format_uptime(runtime.started_at)}"
    )


def _usage_line(db: Any, settings: Any) -> str:
    day = utc_day()
    spent = db.ai_spend(day) if db is not None else 0.0
    calls = db.ai_calls(day) if db is not None else 0
    limit = float(getattr(settings, "ai_daily_budget_usd", 0) or 0)
    per_user = float(getattr(settings, "ai_user_daily_budget_usd", 0) or 0)
    cap = f" / ${limit:.2f}" if limit else ""
    return (
        f"• today: *${spent:.2f}*{cap} · {calls} ai calls\n"
        f"• per-user cap: ${per_user:.2f}"
    )


def _counts_line(db: Any) -> str:
    if db is None:
        return "• database not ready"
    stats = db.stats()
    return (
        f"• {stats.get('members', 0)} members · {stats.get('messages', 0)} turns · "
        f"{stats.get('notes', 0)} notes · {stats.get('feedback', 0)} feedback rows\n"
        f"• {stats.get('reminders', 0)} reminders · {stats.get('tasks', 0)} open tasks · "
        f"{stats.get('open_polls', 0)} open polls"
    )


def _personal_lines(db: Any, user_id: str) -> str:
    if db is None:
        return "• no database"
    reminders = db.list_reminders(user_id)
    tasks = db.list_tasks(user_id)
    next_reminder = ""
    if reminders:
        next_reminder = _short(reminders[0].get("text") or "", 80)
    return (
        f"• {len(tasks)} open tasks · {len(reminders)} reminders"
        + (f" · next: {next_reminder}" if next_reminder else "")
    )


def _quality_lines(db: Any) -> str:
    if db is None:
        return "• no database"
    text = format_quality(db, 7)
    lines = [line for line in text.splitlines() if line.startswith("•")]
    return "\n".join(lines[:4]) if lines else "• no ratings yet"


def _feature_lines(db: Any) -> str:
    if db is None:
        return "• no database"
    help_count = len(db.list_help_channels())
    anchor_count = len(db.anchors())
    snippet_count = len(db.list_snippets())
    faq_count = len(db.list_faq(500))
    mcp_count = len(db.mcp_servers())
    return (
        f"• {help_count} help channels · {faq_count} FAQ entries\n"
        f"• {anchor_count} anchors · {snippet_count} snippets · {mcp_count} MCP servers"
    )


def _db_size(db: Any) -> str:
    try:
        size = os.path.getsize(db.path)
    except Exception:
        return "unknown"
    if size > 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / 1024:.0f} KB"


def build_home(
    db: Any,
    settings: Any,
    user_id: str,
    *,
    message_line: str = "",
    can_configure: bool = False,
) -> list[dict[str, Any]]:
    """Pure-ish Block Kit builder for the operator Home tab, unit-testable."""
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": str(getattr(settings, "bot_name", "chicen nugget"))},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"home for <@{user_id}> · `{_db_size(db)}` database",
                }
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "*runtime*\n" + _status_line(db, settings)}},
    ]
    if can_configure:
        blocks.extend(_behavior_blocks(db))
        blocks.extend(_setup_blocks(db, settings))
    blocks.extend(
        [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*spend*\n" + _usage_line(db, settings)}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "*workspace*\n" + _counts_line(db)}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "*you*\n" + _personal_lines(db, user_id)}},
        ]
    )
    blocks.extend(_quick_add_blocks())
    blocks.extend(_task_blocks(db, user_id))
    blocks.extend(_reminder_blocks(db, user_id))
    blocks.extend(_mute_blocks(db, user_id))
    if message_line:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": "*messages*\n" + message_line}}
        )
    blocks.extend(
        [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*quality · 7 days*\n" + _quality_lines(db)}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "*surfaces*\n" + _feature_lines(db)}},
            {"type": "divider"},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "nugget_home_refresh",
                        "text": {"type": "plain_text", "text": "Refresh"},
                    },
                    {
                        "type": "button",
                        "action_id": "nugget_home_stop",
                        "text": {"type": "plain_text", "text": "Stop my turns"},
                        "style": "danger",
                    },
                ],
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "toggles save instantly · setup buttons open the same forms as `/nugget setup`",
                    }
                ],
            },
        ]
    )
    return blocks[:50]


def _operator(user_id: str) -> bool:
    """True when the Home tab may show spend, quality and workspace counts."""
    settings = runtime.settings
    if not user_id:
        return False
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    is_admin = getattr(settings, "is_admin", None)
    return bool(is_admin(user_id)) if callable(is_admin) else False


def _owner_private(user_id: str) -> bool:
    """Owner-only stats (message counts) follow ADMIN_PRIVATE_ACCESS."""
    settings = runtime.settings
    if not user_id:
        return False
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    access = getattr(settings, "private_access", None)
    return bool(access(user_id)) if callable(access) else False


def _can_configure(user_id: str) -> bool:
    """Setup buttons and config toggles follow the same gate as `/nugget setup`."""
    from bot.config import Settings

    settings = runtime.settings
    if not user_id:
        return False
    if user_id == getattr(settings, "owner_user_id", ""):
        return True
    if isinstance(settings, Settings):
        return settings.private_access(user_id)
    is_admin = getattr(settings, "is_admin", None)
    return bool(is_admin(user_id)) if callable(is_admin) else False


def build_guest_home(db: Any, settings: Any, user_id: str) -> list[dict[str, Any]]:
    """The member Home tab.

    The full tab exposes AI spend, database size, workspace totals and answer
    quality, which belong to the operator. Everyone still gets quick add, their
    own tasks, reminders, quiet mode and the stop button.
    """
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": str(getattr(settings, "bot_name", "chicen nugget")),
            },
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"home for <@{user_id}>" if user_id else "home"}
            ],
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*you*\n" + _personal_lines(db, user_id)},
        },
    ]
    blocks.extend(_quick_add_blocks())
    blocks.extend(_task_blocks(db, user_id))
    blocks.extend(_reminder_blocks(db, user_id))
    blocks.extend(_mute_blocks(db, user_id))
    blocks.extend(
        [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "*commands*\n"
                        "• `/nugget help` shows everything\n"
                        "• `/nugget todo` lists every task\n"
                        "• `/nugget reminders` lists every reminder"
                    ),
                },
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "nugget_home_refresh",
                        "text": {"type": "plain_text", "text": "Refresh"},
                    },
                    {
                        "type": "button",
                        "action_id": "nugget_home_stop",
                        "text": {"type": "plain_text", "text": "Stop my turns"},
                        "style": "danger",
                    },
                ],
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "spend, quality and workspace stats are visible to the owner",
                    }
                ],
            },
        ]
    )
    return blocks


async def _message_line() -> str:
    owner = getattr(runtime.settings, "owner_user_id", "")
    if not owner:
        return ""
    try:
        count = await message_stats.messages_sent_cached(message_stats.today())
        avg, samples = await message_stats.average_per_day(14, user_id=owner, fill=False)
    except Exception:  # noqa: BLE001 - the Home tab still works without this
        return ""
    if count < 0:
        return "• couldn't count today's messages."
    line = f"• today: *{count}*"
    if avg is not None and samples:
        line += f" · cached {samples}-day average: *{avg:.0f}/day*"
    return line


async def publish_home(client: Any, user_id: str) -> None:
    try:
        operator = _operator(user_id)
        message_line = await _message_line() if _owner_private(user_id) else ""
        blocks = (
            build_home(
                runtime.db,
                runtime.settings,
                user_id,
                message_line=message_line,
                can_configure=_can_configure(user_id),
            )
            if operator
            else build_guest_home(runtime.db, runtime.settings, user_id)
        )
        await client.views_publish(
            user_id=user_id,
            view={
                "type": "home",
                "blocks": blocks,
            },
        )
    except Exception:  # noqa: BLE001 - App Home is optional
        logger.warning("could not publish App Home for %s", user_id, exc_info=True)


async def on_app_home_opened(event: dict[str, Any], client) -> None:
    if event.get("tab") not in {None, "home"}:
        return
    user_id = event.get("user") or ""
    if user_id:
        await publish_home(client, user_id)


async def cmd_home(ack, command, client) -> None:
    await ack()
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id:
        await publish_home(client, user_id)
    await post_ephemeral(
        client,
        channel_id,
        user_id,
        "updated the Home tab. open the app's Home tab to see it.",
    )


async def on_home_refresh(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if user_id:
        await publish_home(client, user_id)


async def _dm_channel(client: Any, user_id: str) -> str:
    try:
        response = await client.conversations_open(users=[user_id])
        channel = (response.get("channel") or {}).get("id") if hasattr(response, "get") else None
        if channel:
            return str(channel)
    except Exception:  # noqa: BLE001 - fall back to the user id
        logger.debug("could not open a DM with %s", user_id, exc_info=True)
    return user_id


async def on_home_stop(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not user_id:
        return
    cancelled = registry.cancel_user(user_id)
    text = f"stopped {cancelled} turn{'s' if cancelled != 1 else ''}." if cancelled else "nothing was running."
    await post_ephemeral(client, await _dm_channel(client, user_id), user_id, text)
    await publish_home(client, user_id)


def _selected(body: dict[str, Any]) -> set[str]:
    actions = body.get("actions") or []
    if not actions:
        return set()
    return {
        str(option.get("value"))
        for option in (actions[0].get("selected_options") or [])
        if option.get("value")
    }


async def on_home_behavior(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not _can_configure(user_id):
        return
    actions = body.get("actions") or []
    if not actions or actions[0].get("action_id") != "nugget_home_behavior":
        return
    selected = _selected(body)
    if runtime.db is not None:
        for key, _ in BEHAVIOR_TOGGLES:
            runtime.db.kv_set(f"config:{key}", "true" if key in selected else "false")
    await publish_home(client, user_id)


async def on_home_tasks(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not user_id:
        return
    actions = body.get("actions") or []
    if not actions or actions[0].get("action_id") != "nugget_home_tasks":
        return
    if runtime.db is not None:
        for value in _selected(body):
            if not value.startswith("task:"):
                continue
            try:
                task_id = int(value.split(":", 1)[1])
            except ValueError:
                continue
            runtime.db.complete_task(task_id, user_id)
    await publish_home(client, user_id)


def _input_value(body: dict[str, Any], block_id: str, action_id: str) -> str:
    state = body.get("state") or (body.get("view") or {}).get("state") or {}
    values = (state or {}).get("values") or {}
    element = (values.get(block_id) or {}).get(action_id) or {}
    value = element.get("value")
    if not value:
        actions = body.get("actions") or []
        if actions and actions[0].get("action_id") == action_id:
            value = actions[0].get("value")
    return str(value or "").strip()


async def on_home_task_add(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    actions = body.get("actions") or []
    if (
        not user_id
        or not actions
        or actions[0].get("action_id") not in {TASK_ADD_ACTION, TASK_INPUT_ACTION}
    ):
        return
    if is_banned(user_id):
        return
    text = _input_value(body, TASK_INPUT_BLOCK, TASK_INPUT_ACTION)
    if text and runtime.db is not None:
        runtime.db.add_task(user_id, text[:300])
    await publish_home(client, user_id)


async def _tell_user(client: Any, user_id: str, text: str) -> None:
    if not user_id:
        return
    await post_ephemeral(client, await _dm_channel(client, user_id), user_id, text)


async def on_home_remind_add(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    actions = body.get("actions") or []
    if (
        not user_id
        or not actions
        or actions[0].get("action_id") not in {REMIND_ADD_ACTION, REMIND_INPUT_ACTION}
    ):
        return
    if is_banned(user_id):
        return
    raw = _input_value(body, REMIND_INPUT_BLOCK, REMIND_INPUT_ACTION)
    if not raw:
        return
    tz = tzinfo()
    parsed = parse_when(raw, tz=tz)
    if parsed is None:
        await _tell_user(
            client,
            user_id,
            "couldn't read the time. try `10m stretch`, `tomorrow 09:00 standup`, "
            "or `daily 08:30 standup`.",
        )
        return
    if runtime.db is None:
        return
    target = dm_target(user_id)
    reminder = create_reminder(
        runtime.db,
        runtime.settings,
        user_id=user_id,
        target=target,
        parsed=parsed,
        text=parsed.rest,
        tz=tz,
    )
    if reminder is None:
        await _tell_user(
            client,
            user_id,
            "you've hit your reminder limit; cancel some first.",
        )
    else:
        await _tell_user(
            client, user_id, confirmation_text(reminder, tz, target)
        )
    await publish_home(client, user_id)


def _reminder_action(value: str) -> tuple[int, str, str] | None:
    parts = value.split(":")
    if len(parts) < 3 or parts[0] != "reminder":
        return None
    try:
        reminder_id = int(parts[1])
    except ValueError:
        return None
    return reminder_id, parts[2], parts[3] if len(parts) > 3 else ""


async def on_home_reminder(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    actions = body.get("actions") or []
    if (
        not user_id
        or not actions
        or actions[0].get("action_id") != "nugget_home_reminder"
    ):
        return
    selected = actions[0].get("selected_option") or {}
    parsed = _reminder_action(str(selected.get("value") or ""))
    if parsed is None or runtime.db is None:
        return
    reminder_id, verb, argument = parsed
    row = runtime.db.reminder(reminder_id)
    if not row or row.get("done") or row.get("user_id") != user_id:
        return
    if verb == "cancel":
        runtime.db.cancel_reminder(reminder_id)
    elif verb == "snooze":
        tz = tzinfo()
        now = datetime.now(tz)
        if argument == "tomorrow":
            when = datetime.combine(
                (now + timedelta(days=1)).date(), time(9, 0), tzinfo=tz
            )
        else:
            try:
                minutes = max(1, int(argument))
            except ValueError:
                return
            when = now + timedelta(minutes=minutes)
        runtime.db.advance_reminder(reminder_id, when)
    await publish_home(client, user_id)


async def on_home_mute(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    actions = body.get("actions") or []
    if (
        not user_id
        or not actions
        or actions[0].get("action_id") != "nugget_home_mute"
    ):
        return
    if runtime.db is not None:
        if "mute" in _selected(body):
            runtime.db.opt_out(user_id, source="home")
        else:
            runtime.db.opt_in(user_id)
    await publish_home(client, user_id)


async def on_home_setup_more(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not _can_configure(user_id):
        return
    await post(
        client,
        user_id,
        "integration setup",
        blocks=integrations.setup_panel_blocks(),
    )


def register(app) -> None:
    app.event("app_home_opened")(on_app_home_opened)
    app.action("nugget_home_refresh")(on_home_refresh)
    app.action("nugget_home_stop")(on_home_stop)
    app.action("nugget_home_behavior")(on_home_behavior)
    app.action("nugget_home_tasks")(on_home_tasks)
    app.action(TASK_ADD_ACTION)(on_home_task_add)
    app.action(TASK_INPUT_ACTION)(on_home_task_add)
    app.action(REMIND_ADD_ACTION)(on_home_remind_add)
    app.action(REMIND_INPUT_ACTION)(on_home_remind_add)
    app.action("nugget_home_reminder")(on_home_reminder)
    app.action("nugget_home_mute")(on_home_mute)
    app.action("nugget_home_setup_more")(on_home_setup_more)


__all__ = [
    "BEHAVIOR_TOGGLES",
    "build_guest_home",
    "build_home",
    "cmd_home",
    "on_app_home_opened",
    "on_home_behavior",
    "on_home_mute",
    "on_home_refresh",
    "on_home_remind_add",
    "on_home_reminder",
    "on_home_setup_more",
    "on_home_stop",
    "on_home_task_add",
    "on_home_tasks",
    "publish_home",
    "register",
]
