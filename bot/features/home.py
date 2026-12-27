"""The App Home tab: a personal launchpad plus settings and owner diagnostics."""

from __future__ import annotations

import logging
import os
import sys
import asyncio
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

import httpx

from bot import integrations, message_stats, weather
from bot.ai.budget import utc_day
from bot.ai.turns import registry
from bot.features.bans import is_banned
from bot.features.feedback import format_quality
from bot.features.stats import format_uptime
from bot.google_oauth import google_access_token
from bot.identity import assistant_name
from bot.reminders import confirmation_text, create_reminder, dm_target
from bot.runtime import runtime
from bot import nonai
from bot.slack_api import post, post_ephemeral, user_info
from bot.utils.text import disarm_broadcasts, escape_mrkdwn, inline_code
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

TASK_INPUT_BLOCK = "nugget_home_task_input"
TASK_INPUT_ACTION = "nugget_home_task_text"
TASK_ADD_ACTION = "nugget_home_task_add"
REMIND_INPUT_BLOCK = "nugget_home_remind_input"
REMIND_INPUT_ACTION = "nugget_home_remind_text"
REMIND_ADD_ACTION = "nugget_home_remind_add"
REMINDER_NEW_ACTION = "nugget_home_reminder_new"
REMINDER_MODAL_CALLBACK = "nugget_home_reminder_modal"
STATUS_ACTION = "nugget_home_status"
GAG_ACTION = "nugget_home_gag"
IDENTITY_ACTION = "nugget_home_identity"
REMINDER_MODAL_TEXT = "nugget_home_reminder_modal_text"
REMINDER_MODAL_WHEN = "nugget_home_reminder_modal_when"
TASK_UNDO_ACTION = "nugget_home_task_undo"

# `db.list_tasks` stops at 30 by default; counts on Home should not.
_TASK_COUNT_LIMIT = 500

# What each connection unlocks, used for the adaptive "next setup" hint.
SETUP_BENEFITS: dict[str, str] = {
    "ai": "models, recaps and ambient replies",
    "google": "calendar, gmail, drive, docs and sheets",
    "github": "repos, issues and pull requests",
    "email": "inbox search and summaries",
    "mac": "control your Mac from chat",
    "boi": "the user-account assistant",
}


def _model(db: Any, settings: Any, key: str, default: str = "") -> str:
    override = db.kv_get(f"config:{key}") if db is not None else None
    return str(override or getattr(settings, key, default) or default)


def _short(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"





def _first_name(name: str) -> str:
    clean = " ".join(str(name or "").split())
    return clean.split(" ", 1)[0] if clean else ""


async def _display_name(client: Any, user_id: str) -> str:
    """The caller's Slack name; user_info's TTL cache keeps republishes cheap."""
    if not user_id:
        return ""
    user = await user_info(client, user_id)
    if not isinstance(user, dict):
        return ""
    profile = user.get("profile") or {}
    name = str(
        profile.get("display_name")
        or user.get("real_name")
        or profile.get("real_name")
        or user.get("name")
        or ""
    ).strip()
    return name


def _aware_now(value: datetime | None = None) -> datetime:
    tz = tzinfo()
    if value is None:
        return datetime.now(tz)
    if value.tzinfo is None:
        return value.replace(tzinfo=tz)
    return value.astimezone(tz)


def _greeting(now: datetime) -> str:
    if 5 <= now.hour < 12:
        return "Good morning"
    if 12 <= now.hour < 18:
        return "Good afternoon"
    return "Good evening"


def _relative_when(when: datetime, now: datetime) -> str:
    seconds = (when - now).total_seconds()
    if seconds < 0:
        late = -seconds
        if late < 60:
            return "due now"
        minutes = int(late // 60)
        if minutes < 60:
            return f"{minutes}m late"
        hours = int(minutes // 60)
        if hours < 24:
            return f"{hours}h late"
        return f"{hours // 24}d late"
    if seconds < 60:
        return "in <1m"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"in {minutes}m"
    hours = int(seconds // 3600)
    if hours < 6:
        return f"in {hours}h"
    if when.date() == now.date():
        return f"today {when:%H:%M}"
    if when.date() == (now + timedelta(days=1)).date():
        return f"tomorrow {when:%H:%M}"
    return when.strftime("%a %H:%M")


def _running_turns(user_id: str) -> int:
    try:
        return sum(1 for turn in registry.all() if turn.user_id == user_id)
    except Exception:  # noqa: BLE001 - a summary line must never break Home
        return 0


def _day_summary(db: Any, user_id: str, now: datetime) -> str:
    tasks = 0
    reminders: list[dict[str, Any]] = []
    if db is not None and user_id:
        try:
            tasks = len(db.list_tasks(user_id, limit=_TASK_COUNT_LIMIT))
        except Exception:  # noqa: BLE001
            tasks = 0
        try:
            reminders = db.list_reminders(user_id)
        except Exception:  # noqa: BLE001
            reminders = []

    whens: list[datetime] = []
    for row in reminders:
        try:
            whens.append(
                datetime.fromtimestamp(float(row.get("next_run") or 0), now.tzinfo)
            )
        except (TypeError, ValueError, OSError):
            continue
    overdue = sum(1 for when in whens if when < now)
    upcoming = sorted(when for when in whens if when >= now)

    running = _running_turns(user_id)
    parts: list[str] = []
    if overdue:
        parts.append(f"{overdue} reminder{'s' if overdue != 1 else ''} overdue")
    if tasks:
        parts.append(f"{tasks} open task{'s' if tasks != 1 else ''}")
    if reminders:
        if upcoming:
            parts.append(f"next reminder {_relative_when(upcoming[0], now)}")
        elif not overdue:
            parts.append(
                f"{len(reminders)} reminder{'s' if len(reminders) != 1 else ''}"
            )
    if running:
        parts.append(f"{running} turn{'s' if running != 1 else ''} running")
    try:
        if db is not None and user_id and db.is_opted_out(user_id):
            parts.append("quiet mode on")
    except Exception:  # noqa: BLE001 - the summary line must never break Home
        pass
    return " · ".join(parts) if parts else "nothing on deck"


def day_summary(db: Any, user_id: str) -> str:
    """The Home summary line, for `/nugget status`."""
    return _day_summary(db, user_id, _aware_now())


def connection_states(db: Any, settings: Any) -> list[dict[str, Any]]:
    return _connection_states(db, settings)


def _parse_iso(value: Any) -> datetime | None:
    raw = str(value or "")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _task_activity(
    db: Any, user_id: str, now: datetime
) -> tuple[int, int, int]:
    """Tasks completed and added in the last seven days, plus the day streak."""
    if db is None or not user_id:
        return 0, 0, 0
    since = now.astimezone(timezone.utc) - timedelta(days=7)
    try:
        rows = db.list_tasks(user_id, show_all=True, limit=500)
    except Exception:  # noqa: BLE001 - a dashboard stat must never break Home
        return 0, 0, 0
    done = 0
    added = 0
    days: set[Any] = set()
    for row in rows:
        created = _parse_iso(row.get("created_at"))
        if created is not None and created >= since:
            added += 1
        if not row.get("done"):
            continue
        completed = _parse_iso(row.get("completed_at"))
        if completed is None:
            continue
        if completed >= since:
            done += 1
        days.add(completed.astimezone(now.tzinfo).date())
    day = now.date()
    if day not in days:
        day -= timedelta(days=1)
    streak = 0
    while day in days:
        streak += 1
        day -= timedelta(days=1)
    return done, added, streak


def _progress_bar(done: int, total: int, width: int = 8) -> str:
    if total <= 0:
        return ""
    filled = max(0, min(width, round(width * done / total)))
    return "▓" * filled + "░" * (width - filled)


def _snapshot_blocks(
    db: Any, user_id: str, now: datetime
) -> list[dict[str, Any]]:
    """A single line of task activity for the last seven days."""
    if db is None or not user_id:
        return []
    done, added, streak = _task_activity(db, user_id, now)
    if not done and not added:
        return []
    bar = _progress_bar(done, max(done, added, 1))
    week = f"{bar} {done} done · {added} added" if added else f"{done} done · 0 added"
    if streak >= 2:
        week += f" · 🔥 {streak}d"
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*this week* · {week}",
            },
        }
    ]


def _attention_blocks(
    db: Any, user_id: str, now: datetime
) -> list[dict[str, Any]]:
    """One prominent card for a reminder that is overdue or due within two hours."""
    if db is None or not user_id:
        return []
    try:
        rows = db.list_reminders(user_id)
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        return []
    for row in rows:
        reminder_id = row.get("id")
        if reminder_id is None:
            continue
        try:
            when = datetime.fromtimestamp(
                float(row.get("next_run") or 0), now.tzinfo
            )
        except (TypeError, ValueError, OSError):
            continue
        seconds = (when - now).total_seconds()
        if seconds > 7200:
            return []
        label = "overdue" if seconds < 0 else "due soon"
        emoji = "⚠️" if seconds < 0 else "⏰"
        text = _escape_mrkdwn(_short(str(row.get("text") or "reminder"), 60))
        return [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"{emoji} *{label}* · {text}\n"
                        f"_{_relative_when(when, now)} · reminder #{reminder_id}_"
                    ),
                },
                "accessory": {
                    "type": "overflow",
                    "action_id": "nugget_home_reminder",
                    "options": _reminder_options(int(reminder_id)),
                },
            }
        ]
    return []


def _escape_mrkdwn(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _event_time(start_raw: str, end_raw: str, tz: Any) -> str:
    if not start_raw:
        return ""
    if "T" not in start_raw:
        return "all day"
    try:
        start = datetime.fromisoformat(start_raw.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        return ""
    if end_raw and "T" in end_raw:
        try:
            end = datetime.fromisoformat(end_raw.replace("Z", "+00:00")).astimezone(tz)
            return f"{start:%H:%M}–{end:%H:%M}"
        except ValueError:
            pass
    return f"{start:%H:%M}"


_CALENDAR_CACHE: dict[
    str, tuple[float, list[dict[str, str]] | None, float]
] = {}
_CALENDAR_TTL = 300.0
_CALENDAR_ERROR_TTL = 60.0


async def _calendar_events(
    db: Any, settings: Any, now: datetime
) -> list[dict[str, str]] | None:
    """Today's primary-calendar events, cached so Home stays fast.

    ``None`` means the calendar is unavailable, so Home hides the block instead
    of claiming the day is clear.
    """
    key = now.date().isoformat()
    cached = _CALENDAR_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < cached[2]:
        return cached[1]

    def remember(
        events: list[dict[str, str]] | None, ttl: float
    ) -> list[dict[str, str]] | None:
        _CALENDAR_CACHE[key] = (time.monotonic(), events, ttl)
        return events

    try:
        token = await google_access_token(db, settings)
    except Exception:  # noqa: BLE001 - no calendar is better than a broken Home
        logger.debug("google token for calendar failed", exc_info=True)
        return remember(None, _CALENDAR_ERROR_TTL)
    if not token:
        return remember(None, _CALENDAR_ERROR_TTL)

    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    try:
        async with httpx.AsyncClient(
            timeout=5.0, headers={"Authorization": f"Bearer {token}"}
        ) as http:
            response = await http.get(
                "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                params={
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": 10,
                    "timeMin": start.isoformat(),
                    "timeMax": end.isoformat(),
                },
            )
        if response.status_code != 200:
            return remember(None, _CALENDAR_ERROR_TTL)
        items = (response.json() or {}).get("items") or []
    except Exception:  # noqa: BLE001 - a calendar outage should not break Home
        logger.debug("calendar fetch failed", exc_info=True)
        return remember(None, _CALENDAR_ERROR_TTL)

    events: list[dict[str, str]] = []
    for item in items:
        start_block = item.get("start") or {}
        end_block = item.get("end") or {}
        start_raw = str(start_block.get("dateTime") or start_block.get("date") or "")
        end_raw = str(end_block.get("dateTime") or end_block.get("date") or "")
        events.append(
            {
                "time": _event_time(start_raw, end_raw, now.tzinfo),
                "title": _short(str(item.get("summary") or "(no title)"), 80),
                "location": _short(str(item.get("location") or ""), 30),
            }
        )
    return remember(events, _CALENDAR_TTL)


def _calendar_blocks(
    events: list[dict[str, str]] | None,
) -> list[dict[str, Any]]:
    if events is None:
        return []
    lines = []
    for event in events[:3]:
        when = str(event.get("time") or "")
        line = "• " + (f"`{inline_code(when)}` " if when else "")
        line += _escape_mrkdwn(str(event.get("title") or "event"))
        location = str(event.get("location") or "")
        if location:
            line += f" · _{_escape_mrkdwn(location)}_"
        lines.append(line)
    if not lines:
        lines.append("_nothing scheduled today_")
    more = max(0, len(events) - 3)
    text = "*calendar · today*\n" + "\n".join(lines)
    if more:
        text += f"\n+{more} more"
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


# Weather is personal but optional; cache it so Home stays fast.
_WEATHER_CACHE: dict[str, tuple[float, str | None, float]] = {}
_WEATHER_TTL = 900.0
_WEATHER_ERROR_TTL = 300.0


async def _weather_line(settings: Any) -> str | None:
    override = runtime.db.kv_get("config:weather_location") if runtime.db else None
    location = override or getattr(settings, "weather_default_location", None)
    if not isinstance(location, str) or not location.strip():
        return None
    key = location.strip().lower()
    cached = _WEATHER_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < cached[2]:
        return cached[1]

    def remember(value: str | None, ttl: float) -> str | None:
        _WEATHER_CACHE[key] = (time.monotonic(), value, ttl)
        return value

    try:
        data = await asyncio.wait_for(weather.current(location), timeout=4.0)
    except Exception:  # noqa: BLE001 - weather is optional on Home
        return remember(None, _WEATHER_ERROR_TTL)
    if not isinstance(data, dict):
        return remember(None, _WEATHER_ERROR_TTL)
    current_data = data.get("current") or {}
    code = current_data.get("weather_code")
    label = weather.WEATHER_CODES.get(code, "unknown")
    temp = current_data.get("temperature_2m")
    if temp is None:
        return remember(None, _WEATHER_ERROR_TTL)
    text = f"{label} · {temp}°C"
    feels = current_data.get("apparent_temperature")
    if isinstance(feels, (int, float)) and feels != temp:
        text += f" (feels {feels}°C)"
    return remember(text, _WEATHER_TTL)


def _chat_url() -> str:
    bot_user_id = str(getattr(runtime, "bot_user_id", "") or "")
    if not bot_user_id:
        return ""
    url = f"https://slack.com/app_redirect?channel={bot_user_id}"
    team_id = str(getattr(runtime, "team_id", "") or "")
    if team_id:
        url += f"&team={team_id}"
    return url


def _chat_button(settings: Any) -> dict[str, Any] | None:
    url = _chat_url()
    if not url:
        return None
    name = _short(str(getattr(settings, "bot_name", "nugget")), 20)
    return {
        "type": "button",
        "action_id": "nugget_home_chat",
        "text": {"type": "plain_text", "text": f"Message {name}"},
        "url": url,
        "style": "primary",
    }


def _connection_states(
    db: Any, settings: Any
) -> list[dict[str, Any]]:
    """What is connected, for both the setup checklist and its next-step hint."""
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
        google_ok = True
    elif google.get("access_token"):
        google_state = "temporary token"
        google_ok = True
    elif google.get("client_id") and google.get("client_secret"):
        google_state = "needs auth"
        google_ok = False
    else:
        google_state = "not set"
        google_ok = False

    github_user = escape_mrkdwn(str(github.get("username") or ""))
    if github.get("token") and github_user:
        github_state = f"@{github_user}"
        github_ok = True
    elif github_user:
        github_state = f"@{github_user} (public)"
        github_ok = False
    else:
        github_state = "not set"
        github_ok = False

    email_ok = bool(email.get("host") and email.get("user") and email.get("password"))
    email_state = "connected" if email_ok else "not set"

    if mac.get("url"):
        mac_state = "bridge"
        mac_ok = True
    elif sys.platform == "darwin":
        mac_state = "local"
        mac_ok = True
    else:
        mac_state = "not set"
        mac_ok = False

    boi_ok = runtime.user_client is not None
    boi_state = (
        f"connected as {escape_mrkdwn(assistant_name(settings, db))}" if boi_ok else "not set"
    )
    ai_ok = bool(getattr(settings, "ai_enabled", False))

    return [
        {
            "key": "ai",
            "label": "AI & models",
            "state": "on" if ai_ok else "off",
            "connected": ai_ok,
        },
        {
            "key": "google",
            "label": "Google",
            "state": google_state,
            "connected": google_ok,
        },
        {
            "key": "github",
            "label": "GitHub",
            "state": github_state,
            "connected": github_ok,
        },
        {
            "key": "email",
            "label": "Email",
            "state": email_state,
            "connected": email_ok,
        },
        {
            "key": "mac",
            "label": "Mac",
            "state": mac_state,
            "connected": mac_ok,
        },
        {
            "key": "boi",
            "label": "Boi",
            "state": boi_state,
            "connected": boi_ok,
        },
    ]


def _behavior_enabled(db: Any, key: str) -> bool:
    """Same default as the setup modal: on unless explicitly set to false."""
    value = db.kv_get(f"config:{key}") if db is not None else None
    return not (isinstance(value, str) and value.strip().lower() == "false")


def _select_option(value: str, label: str) -> dict[str, Any]:
    return {"text": {"type": "plain_text", "text": label}, "value": value}


def _behavior_blocks(db: Any) -> list[dict[str, Any]]:
    """Admin-only behaviour toggles plus the UNSUBSCRIBE gag and post identity."""
    options = [_select_option(key, label) for key, label in BEHAVIOR_TOGGLES]
    checked = [
        option
        for option, (key, _) in zip(options, BEHAVIOR_TOGGLES)
        if _behavior_enabled(db, key)
    ]
    checkboxes: dict[str, Any] = {
        "type": "checkboxes",
        "action_id": "nugget_home_behavior",
        "options": options,
    }
    if checked:
        checkboxes["initial_options"] = checked

    def _select(
        action_id: str,
        choices: tuple[tuple[str, str], ...],
        current: str,
        placeholder: str,
    ) -> dict[str, Any]:
        built = [_select_option(value, label) for value, label in choices]
        initial = next((o for o in built if o["value"] == current), built[0])
        return {
            "type": "static_select",
            "action_id": action_id,
            "placeholder": {"type": "plain_text", "text": placeholder},
            "options": built,
            "initial_option": initial,
        }

    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*behavior* · admins only"},
        },
        {"type": "actions", "elements": [checkboxes]},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*UNSUBSCRIBE gag*\nanswers a bare UNSUBSCRIBE in a thread with RESUBSCRIBE",
            },
            "accessory": _select(
                GAG_ACTION, nonai.GAG_MODES, nonai.gag_mode(db), "UNSUBSCRIBE gag"
            ),
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*canned post identity*\nwho non-AI posts like the gag appear as",
            },
            "accessory": _select(
                IDENTITY_ACTION, nonai.IDENTITIES, nonai.identity(db), "identity"
            ),
        },
    ]


def _admin_blocks(
    db: Any, settings: Any, *, can_configure: bool
) -> list[dict[str, Any]]:
    """One compact, clearly separated card for admin-only setup and diagnostics."""
    states = _connection_states(db, settings)
    connected = sum(1 for state in states if state["connected"])
    missing = [state for state in states if not state["connected"]]
    setup_line = (
        f"{connected}/{len(states)} connected"
        if missing
        else "everything is connected ✓"
    )

    day = utc_day()
    spent = db.ai_spend(day) if db is not None else 0.0
    calls = db.ai_calls(day) if db is not None else 0
    limit = float(getattr(settings, "ai_daily_budget_usd", 0) or 0)
    cap = f" / ${limit:.2f}" if limit else ""

    text = (
        "*admin* · setup and diagnostics · admins only\n"
        f"*setup* {setup_line}\n"
        f"*spend today* ${spent:.2f}{cap} · {calls} calls"
    )
    actions: list[dict[str, Any]] = []
    if can_configure:
        actions.append(
            {
                "type": "button",
                "action_id": "nugget_home_setup_more",
                "text": {"type": "plain_text", "text": "Setup"},
            }
        )
    actions.append(
        {
            "type": "button",
            "action_id": STATUS_ACTION,
            "text": {"type": "plain_text", "text": "Status"},
        }
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text},
        },
        {"type": "actions", "elements": actions},
    ]

    if missing:
        first = missing[0]
        if first["key"] == "boi":
            hint = "next: add a Slack user token for boi in `.env` (see README)."
        else:
            hint = (
                f"next: connect *{first['label']}* for "
                f"{SETUP_BENEFITS.get(first['key'], 'open setup')}."
            )
    else:
        hint = "`/nugget setup status` checks every credential."
    blocks.append(
        {"type": "context", "elements": [{"type": "mrkdwn", "text": hint}]}
    )
    return blocks


def _task_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    try:
        tasks = db.list_tasks(user_id, limit=_TASK_COUNT_LIMIT)
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        return []
    if not tasks:
        return []
    shown = tasks[:8]
    options = [
        {
            "text": {"type": "plain_text", "text": _short(str(task.get("title") or "task"), 70)},
            "value": f"task:{task.get('id')}",
        }
        for task in shown
        if task.get("id") is not None
    ]
    if not options:
        return []
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*open tasks · {len(tasks)}* · check one to finish it",
            },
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
    if len(tasks) > len(options):
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"+{len(tasks) - len(options)} more · `/nugget todo all`",
                    }
                ],
            }
        )
    return blocks


def _notes_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    """A compact list of the caller's recent notes, only when they exist."""
    if db is None or not user_id:
        return []
    try:
        notes = db.user_notes(user_id, limit=3)
    except Exception:  # noqa: BLE001 - a dashboard stat must never break Home
        return []
    if not notes:
        return []
    lines = []
    for note in notes:
        lines.append(f"• {disarm_broadcasts(_escape_mrkdwn(_short(str(note.get('text') or ''), 80)))}")
    text = "*notes* · your recent ones\n" + "\n".join(lines)
    if len(notes) == 3:
        text += "\n_ask me what i remember to see the rest_"
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


def _empty_day_blocks() -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*your day*\n"
                    "Nothing queued yet. Add a task or a reminder above."
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": REMINDER_NEW_ACTION,
                    "text": {"type": "plain_text", "text": "Set a reminder"},
                }
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "try `10m stretch` for a reminder · `buy milk` for a task",
                }
            ],
        },
    ]


def _input_block_id(base: str, nonce: int) -> str:
    """Slack keeps typed text while a block_id stays the same; a new id clears it."""
    return base if nonce <= 0 else f"{base}.{nonce}"


def _quick_add_blocks(nonce: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*quick add* · type a line and press Enter"},
        },
        {
            "type": "input",
            "block_id": _input_block_id(TASK_INPUT_BLOCK, nonce),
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
            "block_id": _input_block_id(REMIND_INPUT_BLOCK, nonce),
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
                    "text": "10m stretch · tomorrow 09:00 standup · daily 08:30 meds",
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


def _reminder_modal() -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": REMINDER_MODAL_CALLBACK,
        "title": {"type": "plain_text", "text": "Set a reminder"},
        "submit": {"type": "plain_text", "text": "Set it"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "I'll DM you when it's time. Recurring reminders repeat "
                        "until you cancel them from the Home tab."
                    ),
                },
            },
            {
                "type": "input",
                "block_id": REMINDER_MODAL_TEXT,
                "label": {
                    "type": "plain_text",
                    "text": "What should I remind you about?",
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": "text",
                    "max_length": 300,
                    "placeholder": {"type": "plain_text", "text": "standup"},
                },
            },
            {
                "type": "input",
                "block_id": REMINDER_MODAL_WHEN,
                "label": {"type": "plain_text", "text": "When?"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "when",
                    "max_length": 100,
                    "placeholder": {"type": "plain_text", "text": "tomorrow 09:00"},
                },
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "10m · tomorrow 09:00 · mon 14:00 · "
                        "daily 08:30 · weekdays 09:00"
                    ),
                },
            },
        ],
    }


def _reminder_blocks(
    db: Any, user_id: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    try:
        all_rows = db.list_reminders(user_id)
    except Exception:  # noqa: BLE001 - the rest of Home should still render
        return []
    if not all_rows:
        return []
    rows = all_rows[:3]

    current = _aware_now(now)
    tz = current.tzinfo
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*reminders* · use ⋯ to snooze or cancel",
            },
            "accessory": {
                "type": "button",
                "action_id": REMINDER_NEW_ACTION,
                "text": {"type": "plain_text", "text": "Set reminder"},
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
        marker = "⚠️ " if when < current else ""
        label = (
            f"{marker}*#{reminder_id}* {disarm_broadcasts(_escape_mrkdwn(_short(str(row.get('text') or 'reminder'), 60)))}\n"
            f"{format_when(when, tz)}{suffix} · {_relative_when(when, current)}"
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
    shown = len(blocks) - 1
    hidden = len(all_rows) - shown
    if hidden > 0:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"+{hidden} more · `/nugget reminders`",
                    }
                ],
            }
        )
    return blocks if len(blocks) > 1 else []


def _reminder_empty_blocks() -> list[dict[str, Any]]:
    """A reminder section for people who have tasks but nothing scheduled."""
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*reminders* · none yet\n"
                    "_set one above or open the form. i'll DM you on time_"
                ),
            },
            "accessory": {
                "type": "button",
                "action_id": REMINDER_NEW_ACTION,
                "text": {"type": "plain_text", "text": "Set reminder"},
            },
        }
    ]


def _mute_blocks(db: Any, user_id: str) -> list[dict[str, Any]]:
    if db is None or not user_id:
        return []
    option = {
        "text": {
            "type": "plain_text",
            "text": "quiet mode: don't reply to me",
        },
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
    return [{"type": "actions", "elements": [element]}]


def _status_blocks(db: Any, settings: Any, message_line: str) -> list[dict[str, Any]]:
    day = utc_day()
    spent = db.ai_spend(day) if db is not None else 0.0
    calls = db.ai_calls(day) if db is not None else 0
    limit = float(getattr(settings, "ai_daily_budget_usd", 0) or 0)
    per_user = float(getattr(settings, "ai_user_daily_budget_usd", 0) or 0)
    cap = f" / ${limit:.2f}" if limit else ""
    stats = db.stats() if db is not None else {}
    bot_model = _model(db, settings, "ai_model", "not set")
    boi_model = _model(db, settings, "ai_assistant_model", "not set")
    code_model = _model(db, settings, "ai_code_model", "not set")
    fields = [
        {
            "type": "mrkdwn",
            "text": (
                f"*runtime*\nbot `{inline_code(str(bot_model))}` · boi `{inline_code(str(boi_model))}`\n"
                f"code `{inline_code(str(code_model))}`"
            ),
        },
        {
            "type": "mrkdwn",
            "text": (
                f"*ai*\n{'on' if getattr(settings, 'ai_enabled', False) else 'off'}"
                f" · up {format_uptime(runtime.started_at)}"
            ),
        },
        {
            "type": "mrkdwn",
            "text": f"*spend today*\n*${spent:.2f}*{cap} · {calls} calls",
        },
        {
            "type": "mrkdwn",
            "text": f"*budget caps*\nuser ${per_user:.2f}",
        },
        {
            "type": "mrkdwn",
            "text": (
                f"*workspace*\n{stats.get('members', 0)} members · "
                f"{stats.get('messages', 0)} turns\n"
                f"{stats.get('notes', 0)} notes · "
                f"{stats.get('feedback', 0)} feedback · "
                f"`{_db_size(db)}` db"
            ),
        },
        {
            "type": "mrkdwn",
            "text": (
                f"*open work*\n{stats.get('reminders', 0)} reminders · "
                f"{stats.get('tasks', 0)} tasks\n"
                f"{stats.get('open_polls', 0)} polls"
            ),
        },
        {
            "type": "mrkdwn",
            "text": f"*quality · 7d*\n{_quality_lines(db)}",
        },
        {
            "type": "mrkdwn",
            "text": f"*surfaces*\n{_feature_lines(db)}",
        },
    ]
    if message_line:
        fields.append(
            {"type": "mrkdwn", "text": f"*messages*\n{message_line}"}
        )
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*status* · owner and admins"},
            "fields": fields,
        }
    ]


def _controls_blocks(settings: Any) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    chat = _chat_button(settings)
    if chat:
        elements.append(chat)
    elements.append(
        {
            "type": "button",
            "action_id": "nugget_home_stop",
            "text": {"type": "plain_text", "text": "Stop my turns"},
            "style": "danger",
        }
    )
    return [{"type": "actions", "elements": elements}]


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
        f"• {help_count} {_plural(help_count, 'help channel')} · "
        f"{faq_count} {_plural(faq_count, 'FAQ entry', 'FAQ entries')}\n"
        f"• {anchor_count} {_plural(anchor_count, 'anchor')} · "
        f"{snippet_count} {_plural(snippet_count, 'snippet')} · "
        f"{mcp_count} {_plural(mcp_count, 'MCP server')}"
    )


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or singular + "s")


def _db_size(db: Any) -> str:
    try:
        size = os.path.getsize(db.path)
    except Exception:
        return "unknown"
    if size > 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / 1024:.0f} KB"


def _greeting_blocks(
    db: Any,
    user_id: str,
    *,
    display_name: str = "",
    now: datetime,
) -> list[dict[str, Any]]:
    name = escape_mrkdwn(_first_name(display_name))
    headline = f"*{_greeting(now)}, {name}* 👋" if name else f"*{_greeting(now)}* 👋"
    summary = _day_summary(db, user_id, now)
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"{headline}\n_{summary}_"},
            "accessory": {
                "type": "button",
                "text": {"type": "plain_text", "text": "Refresh"},
                "action_id": "nugget_home_refresh",
            },
        }
    ]


def _notice_blocks(notice: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The result of the action the user just took, shown where they took it."""
    if not notice or not notice.get("text"):
        return []
    block: dict[str, Any] = {
        "type": "section",
        "text": {"type": "mrkdwn", "text": str(notice["text"])},
    }
    undo = notice.get("undo_task")
    if undo is not None:
        block["accessory"] = {
            "type": "button",
            "action_id": TASK_UNDO_ACTION,
            "text": {"type": "plain_text", "text": "Undo"},
            "value": str(undo),
        }
    return [block]


def _personal_blocks(
    db: Any,
    settings: Any,
    user_id: str,
    *,
    display_name: str,
    current: datetime,
    calendar_events: list[dict[str, str]] | None,
    weather_line: str | None,
    notice: dict[str, Any] | None,
    input_nonce: int,
) -> list[dict[str, Any]]:
    """Everything above the admin card, shared by the operator and member tabs."""
    stamp = current.strftime("%a %d %b · %H:%M")
    context = (
        f"your home · updated {stamp} · private to you"
        if user_id
        else f"home · updated {stamp}"
    )
    if weather_line:
        context += f" · {weather_line}"
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": str(getattr(settings, "bot_name", "chicen nugget")),
            },
        },
        {"type": "context", "elements": [{"type": "mrkdwn", "text": context}]},
        *_greeting_blocks(db, user_id, display_name=display_name, now=current),
        *_attention_blocks(db, user_id, current),
        *_calendar_blocks(calendar_events),
        *_snapshot_blocks(db, user_id, current),
        {"type": "divider"},
        *_notice_blocks(notice),
        *_quick_add_blocks(input_nonce),
    ]
    reminders = _reminder_blocks(db, user_id, current)
    tasks = _task_blocks(db, user_id)
    if reminders or tasks:
        blocks.extend(reminders if reminders else _reminder_empty_blocks())
        blocks.extend(tasks)
    else:
        blocks.extend(_empty_day_blocks())
    blocks.extend(_notes_blocks(db, user_id))
    blocks.extend(_mute_blocks(db, user_id))
    return blocks


def _footer(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def build_home(
    db: Any,
    settings: Any,
    user_id: str,
    *,
    can_configure: bool = False,
    display_name: str = "",
    now: datetime | None = None,
    calendar_events: list[dict[str, str]] | None = None,
    weather_line: str | None = None,
    notice: dict[str, Any] | None = None,
    input_nonce: int = 0,
) -> list[dict[str, Any]]:
    """Pure-ish Block Kit builder for the operator Home tab, unit-testable."""
    blocks = _personal_blocks(
        db,
        settings,
        user_id,
        display_name=display_name,
        current=_aware_now(now),
        calendar_events=calendar_events,
        weather_line=weather_line,
        notice=notice,
        input_nonce=input_nonce,
    )
    blocks.extend(
        [
            {"type": "divider"},
            *_admin_blocks(db, settings, can_configure=can_configure),
            *(
                [{"type": "divider"}, *_behavior_blocks(db)]
                if can_configure
                else []
            ),
            {"type": "divider"},
            *_controls_blocks(settings),
            _footer(
                "private to you · `/nugget home` refreshes · `/nugget help` lists everything"
            ),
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


def build_guest_home(
    db: Any,
    settings: Any,
    user_id: str,
    *,
    display_name: str = "",
    now: datetime | None = None,
    weather_line: str | None = None,
    notice: dict[str, Any] | None = None,
    input_nonce: int = 0,
) -> list[dict[str, Any]]:
    """The member Home tab.

    The full tab exposes AI spend, database size, workspace totals and answer
    quality, which belong to the operator. Everyone still gets the greeting,
    quick add, their own tasks, reminders, quiet mode, commands and stop button.
    """
    blocks = _personal_blocks(
        db,
        settings,
        user_id,
        display_name=display_name,
        current=_aware_now(now),
        calendar_events=None,
        weather_line=weather_line,
        notice=notice,
        input_nonce=input_nonce,
    )
    blocks.extend(
        [
            {"type": "divider"},
            *_controls_blocks(settings),
            _footer(
                "private to you · `/nugget help` shows what i can do · @mention me in a channel to ask something"
            ),
        ]
    )
    return blocks[:50]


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


# Per-user counter behind the quick-add block ids; bumping it clears the inputs.
_INPUT_NONCE: dict[str, int] = {}


def _clear_inputs(user_id: str) -> None:
    _INPUT_NONCE[user_id] = _INPUT_NONCE.get(user_id, 0) + 1


async def _nothing() -> None:
    return None


async def publish_home(
    client: Any, user_id: str, *, notice: dict[str, Any] | None = None
) -> None:
    try:
        operator = _operator(user_id)
        private = _owner_private(user_id)
        now = datetime.now(tzinfo())
        # The name, calendar and weather are independent network calls.
        display_name, calendar_events, weather_line = await asyncio.gather(
            _display_name(client, user_id),
            _calendar_events(runtime.db, runtime.settings, now)
            if operator and private
            else _nothing(),
            # The place is the owner's, so nobody else gets its weather.
            _weather_line(runtime.settings) if private else _nothing(),
        )
        common = {
            "display_name": display_name,
            "now": now,
            "weather_line": weather_line,
            "notice": notice,
            "input_nonce": _INPUT_NONCE.get(user_id, 0),
        }
        blocks = (
            build_home(
                runtime.db,
                runtime.settings,
                user_id,
                can_configure=_can_configure(user_id),
                calendar_events=calendar_events,
                **common,
            )
            if operator
            else build_guest_home(runtime.db, runtime.settings, user_id, **common)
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


def _notice(text: str, *, undo_task: int | None = None) -> dict[str, Any]:
    return {"text": text, "undo_task": undo_task}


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


async def on_home_stop(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not user_id:
        return
    cancelled = registry.cancel_user(user_id)
    text = (
        f"⏹ stopped {cancelled} turn{'s' if cancelled != 1 else ''}."
        if cancelled
        else "nothing was running."
    )
    await publish_home(client, user_id, notice=_notice(text))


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


def _selected_value(body: dict[str, Any]) -> str:
    actions = body.get("actions") or []
    option = (actions[0].get("selected_option") if actions else None) or {}
    return str(option.get("value") or "")


async def on_home_gag(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not _can_configure(user_id):
        return
    actions = body.get("actions") or []
    if not actions or actions[0].get("action_id") != GAG_ACTION:
        return
    mode = nonai.normalize_gag(_selected_value(body))
    if mode and runtime.db is not None:
        runtime.db.kv_set(nonai.GAG_KEY, mode)
    await publish_home(client, user_id)


async def on_home_identity(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not _can_configure(user_id):
        return
    actions = body.get("actions") or []
    if not actions or actions[0].get("action_id") != IDENTITY_ACTION:
        return
    who = nonai.normalize_identity(_selected_value(body))
    if who and runtime.db is not None:
        runtime.db.kv_set(nonai.IDENTITY_KEY, who)
    await publish_home(client, user_id)


async def on_home_tasks(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not user_id:
        return
    actions = body.get("actions") or []
    if not actions or actions[0].get("action_id") != "nugget_home_tasks":
        return
    finished: list[tuple[int, str]] = []
    if runtime.db is not None:
        for option in actions[0].get("selected_options") or []:
            value = str(option.get("value") or "")
            if not value.startswith("task:"):
                continue
            try:
                task_id = int(value.split(":", 1)[1])
            except ValueError:
                continue
            if runtime.db.complete_task(task_id, user_id):
                title = str((option.get("text") or {}).get("text") or "task")
                finished.append((task_id, title))
    notice = None
    if len(finished) == 1:
        task_id, title = finished[0]
        notice = _notice(f"✅ done · {_escape_mrkdwn(title)}", undo_task=task_id)
    elif finished:
        notice = _notice(f"✅ finished {len(finished)} tasks")
    await publish_home(client, user_id, notice=notice)


async def on_home_task_undo(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    actions = body.get("actions") or []
    if not user_id or not actions or actions[0].get("action_id") != TASK_UNDO_ACTION:
        return
    try:
        task_id = int(str(actions[0].get("value") or ""))
    except ValueError:
        return
    notice = None
    if runtime.db is not None and runtime.db.uncomplete_task(task_id, user_id):
        notice = _notice("↩️ back on your list")
    await publish_home(client, user_id, notice=notice)


def _input_value(body: dict[str, Any], block_id: str, action_id: str) -> str:
    state = body.get("state") or (body.get("view") or {}).get("state") or {}
    values = (state or {}).get("values") or {}
    element: dict[str, Any] = {}
    for key, block in values.items():
        if key == block_id or str(key).startswith(block_id + "."):
            candidate = (block or {}).get(action_id) or {}
            if candidate.get("value"):
                element = candidate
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
    notice = None
    if text and runtime.db is not None:
        if runtime.db.add_task(user_id, text[:300]):
            _clear_inputs(user_id)
            notice = _notice(f"📝 added · {_escape_mrkdwn(_short(text, 80))}")
        else:
            notice = _notice("⚠️ your list is full (200 open tasks). finish a few first.")
    await publish_home(client, user_id, notice=notice)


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
        # Keep the typed text so it can be fixed instead of retyped.
        await publish_home(
            client,
            user_id,
            notice=_notice(
                "⚠️ couldn't read the time in that. try `10m stretch`, "
                "`tomorrow 09:00 standup` or `daily 08:30 standup`."
            ),
        )
        return
    if runtime.db is None:
        return
    await _create_and_report(user_id, parsed, parsed.rest, tz, client)


async def _create_and_report(
    user_id: str, parsed: Any, text: str, tz: Any, client: Any
) -> None:
    target = dm_target(user_id)
    reminder = create_reminder(
        runtime.db,
        runtime.settings,
        user_id=user_id,
        target=target,
        parsed=parsed,
        text=text,
        tz=tz,
    )
    if reminder is None:
        notice = _notice("⚠️ you've hit your reminder limit. cancel one below first.")
    else:
        _clear_inputs(user_id)
        notice = _notice("⏰ " + confirmation_text(reminder, tz, target))
    await publish_home(client, user_id, notice=notice)


def _modal_value(view: dict[str, Any], block_id: str, action_id: str) -> str:
    values = (view.get("state") or {}).get("values") or {}
    element = (values.get(block_id) or {}).get(action_id) or {}
    return str(element.get("value") or "").strip()


async def on_home_reminder_new(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    trigger_id = str(body.get("trigger_id") or "")
    if not user_id or not trigger_id or is_banned(user_id):
        return
    try:
        await client.views_open(trigger_id=trigger_id, view=_reminder_modal())
    except Exception:  # noqa: BLE001 - the Home tab still works without the modal
        logger.warning(
            "could not open the reminder modal for %s", user_id, exc_info=True
        )


async def on_home_reminder_submit(ack, body, view, client) -> None:
    user_id = str((body.get("user") or {}).get("id") or "")
    text = _modal_value(view, REMINDER_MODAL_TEXT, "text")
    when = _modal_value(view, REMINDER_MODAL_WHEN, "when")
    if not user_id or is_banned(user_id):
        await ack()
        return
    tz = tzinfo()
    raw = f"{when} {text}".strip()
    parsed = parse_when(raw, tz=tz) if raw else None
    if parsed is None:
        await ack(
            response_action="errors",
            errors={
                REMINDER_MODAL_WHEN: (
                    "couldn't read that time. try `10m`, `tomorrow 09:00`, "
                    "or `daily 08:30`."
                )
            },
        )
        return
    await ack()
    if runtime.db is None:
        return
    await _create_and_report(user_id, parsed, text or parsed.rest, tz, client)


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
    tz = tzinfo()
    if verb == "cancel":
        runtime.db.cancel_reminder(reminder_id)
        notice = _notice(f"🗑️ cancelled reminder #{reminder_id}")
    elif verb == "snooze":
        now = datetime.now(tz)
        if argument == "tomorrow":
            when = datetime.combine(
                (now + timedelta(days=1)).date(), dtime(9, 0), tzinfo=tz
            )
        else:
            try:
                # cap at a week: the snooze value is user-controlled and a huge
                # number would overflow the datetime math
                minutes = max(1, min(10080, int(argument)))
            except ValueError:
                return
            when = now + timedelta(minutes=minutes)
        runtime.db.advance_reminder(reminder_id, when)
        notice = _notice(
            f"😴 snoozed #{reminder_id} until {format_when(when, tz)}"
        )
    else:
        return
    await publish_home(client, user_id, notice=notice)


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


async def on_home_status(ack, body, client) -> None:
    await ack()
    user_id = str((body.get("user") or {}).get("id") or "")
    if not _operator(user_id):
        return
    message_line = await _message_line() if _owner_private(user_id) else ""
    await post(
        client,
        user_id,
        "status",
        blocks=_status_blocks(runtime.db, runtime.settings, message_line),
    )


def register(app) -> None:
    app.event("app_home_opened")(on_app_home_opened)
    app.action("nugget_home_refresh")(on_home_refresh)
    app.action("nugget_home_stop")(on_home_stop)
    app.action("nugget_home_behavior")(on_home_behavior)
    app.action(GAG_ACTION)(on_home_gag)
    app.action(IDENTITY_ACTION)(on_home_identity)
    app.action("nugget_home_tasks")(on_home_tasks)
    app.action(TASK_UNDO_ACTION)(on_home_task_undo)
    app.action(TASK_ADD_ACTION)(on_home_task_add)
    app.action(TASK_INPUT_ACTION)(on_home_task_add)
    app.action(REMIND_ADD_ACTION)(on_home_remind_add)
    app.action(REMIND_INPUT_ACTION)(on_home_remind_add)
    app.action(REMINDER_NEW_ACTION)(on_home_reminder_new)
    app.view(REMINDER_MODAL_CALLBACK)(on_home_reminder_submit)
    app.action("nugget_home_reminder")(on_home_reminder)
    app.action("nugget_home_mute")(on_home_mute)
    app.action("nugget_home_setup_more")(on_home_setup_more)
    app.action(STATUS_ACTION)(on_home_status)


__all__ = [
    "BEHAVIOR_TOGGLES",
    "build_guest_home",
    "build_home",
    "cmd_home",
    "connection_states",
    "day_summary",
    "on_app_home_opened",
    "on_home_behavior",
    "on_home_gag",
    "on_home_identity",
    "on_home_mute",
    "on_home_refresh",
    "on_home_remind_add",
    "on_home_reminder",
    "on_home_reminder_new",
    "on_home_reminder_submit",
    "on_home_setup_more",
    "on_home_status",
    "on_home_stop",
    "on_home_task_add",
    "on_home_task_undo",
    "on_home_tasks",
    "publish_home",
    "register",
]
