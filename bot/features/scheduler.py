"""Background loop for reminders and the optional daily admin digest."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime

from bot.features import ai_tasks, hackatime_watch, morning, news, recaps, retention, sky, watchers, weekly, wrapup
from bot.features.stats import build_digest
from bot.reminders import create_reminder, dm_target
from bot.runtime import runtime
from bot.slack_api import post
from bot.utils.timeparse import next_occurrence, parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

TICK_SECONDS = 15
_task: asyncio.Task | None = None
_scheduled_jobs: set[asyncio.Task] = set()


def start() -> asyncio.Task:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(), name="chicen-nugget-scheduler")
    return _task


async def stop() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
    _task = None


async def _loop() -> None:
    _ensure_digest_job()
    _ensure_recap_jobs()
    while True:
        try:
            _ensure_optional_jobs()
            await _tick()
            await watchers.tick()
            await news.tick()
            await hackatime_watch.tick()
            await retention.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduler tick failed")
        if runtime.db is not None:
            try:
                runtime.db.expire_pending_actions()
                runtime.db.expire_anchor_proposals()
            except Exception:
                logger.exception("could not expire stale proposals")
        await asyncio.sleep(TICK_SECONDS)


def _personal_updates_on() -> bool:
    """Whether the owner wants personal DMs like the digest and recap reminder."""
    return not runtime.db or runtime.db.kv_get("config:personal_updates") != "false"


def _ensure_digest_job() -> None:
    if (runtime.db and runtime.db.kv_get("config:daily_digest") == "false") or not _personal_updates_on():
        if runtime.db:
            runtime.db.cancel_reminders_by_kind("digest")
        return
    settings = runtime.settings
    if not settings.daily_digest_time or not settings.owner_user_id:
        return
    existing = runtime.db.find_recurring("digest", settings.owner_user_id)
    if existing:
        return
    parsed = parse_when(f"daily {settings.daily_digest_time} daily digest", tz=tzinfo())
    if not parsed:
        logger.warning("could not parse DAILY_DIGEST_TIME=%s", settings.daily_digest_time)
        return
    reminder = create_reminder(
        runtime.db,
        settings,
        user_id=settings.owner_user_id,
        target=dm_target(settings.owner_user_id),
        parsed=parsed,
        text="daily digest",
        tz=tzinfo(),
        kind="digest",
    )
    if reminder:
        logger.info("daily digest scheduled for %s", settings.daily_digest_time)


def _ensure_recap_jobs() -> None:
    settings = runtime.settings
    channel = recaps.recap_channel_id()
    if not channel or not settings.owner_user_id or not settings.recap_time or (runtime.db and runtime.db.kv_get("config:recaps") == "false"):
        if runtime.db:
            runtime.db.cancel_reminders_by_kind("recap_public")
            runtime.db.cancel_reminders_by_kind("recap_reminder")
        return
    tz = tzinfo()

    existing = runtime.db.find_recurring("recap_public", settings.owner_user_id) if runtime.db else None
    if existing and existing.get("target") != channel:
        if runtime.db:
            runtime.db.cancel_reminders_by_kind("recap_public")
        existing = None

    if not existing:
        parsed = parse_when(f"daily {settings.recap_time} daily recap", tz=tz)
        if parsed:
            reminder = create_reminder(
                runtime.db,
                settings,
                user_id=settings.owner_user_id,
                target=channel,
                parsed=parsed,
                text="daily recap",
                tz=tz,
                kind="recap_public",
            )
            if reminder:
                logger.info("daily recap scheduled for %s in %s", settings.recap_time, channel)
        else:
            logger.warning("could not parse RECAP_TIME=%s", settings.recap_time)

    if not settings.recap_reminder_minutes or not _personal_updates_on():
        return
    if runtime.db and runtime.db.find_recurring("recap_reminder", settings.owner_user_id):
        return
    reminder_time = _shift_hhmm(settings.recap_time or "00:00", -settings.recap_reminder_minutes)
    parsed = parse_when(f"daily {reminder_time} recap reminder", tz=tz)
    if not parsed:
        logger.warning("could not parse recap reminder time %s", reminder_time)
        return
    reminder = create_reminder(
        runtime.db,
        settings,
        user_id=settings.owner_user_id,
        target=dm_target(settings.owner_user_id),
        parsed=parsed,
        text=(
            f"your daily recap is in {settings.recap_reminder_minutes} minutes: "
            "get ready to send it!"
        ),
        tz=tz,
        kind="recap_reminder",
    )
    if reminder:
        logger.info("daily recap reminder scheduled for %s", reminder_time)


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def _valid_hhmm(value: str) -> bool:
    try:
        datetime.strptime(value, "%H:%M")
        return True
    except (TypeError, ValueError):
        return False


def _ensure_optional_job(
    *,
    kind: str,
    enabled_key: str,
    time_key: str,
    default_time: str,
    label: str,
) -> None:
    db = runtime.db
    settings = runtime.settings
    if db is None or not settings.owner_user_id:
        return
    if not _truthy(db.kv_get(f"config:{enabled_key}")) or not _personal_updates_on():
        if db.find_recurring(kind, settings.owner_user_id):
            db.cancel_reminders_by_kind(kind)
        return
    if db.find_recurring(kind, settings.owner_user_id):
        return
    when = str(db.kv_get(f"config:{time_key}") or default_time).strip()
    if not _valid_hhmm(when):
        logger.warning("invalid %s time %r", kind, when)
        return
    parsed = parse_when(f"daily {when} {label}", tz=tzinfo())
    if not parsed:
        return
    reminder = create_reminder(
        db,
        settings,
        user_id=settings.owner_user_id,
        target=dm_target(settings.owner_user_id),
        parsed=parsed,
        text=label,
        tz=tzinfo(),
        kind=kind,
    )
    if reminder:
        logger.info("%s scheduled for %s", kind, when)


def _ensure_optional_jobs() -> None:
    _ensure_optional_job(
        kind="wrapup",
        enabled_key="wrapup",
        time_key="wrapup_time",
        default_time="22:00",
        label="end-of-day wrap-up",
    )
    _ensure_optional_job(
        kind="morning",
        enabled_key="morning",
        time_key="morning_time",
        default_time="08:00",
        label="morning DM",
    )
    _ensure_optional_job(
        kind="sky",
        enabled_key="sky",
        time_key="sky_time",
        default_time="20:00",
        label="sky check",
    )
    _ensure_weekly_job()


def _ensure_weekly_job() -> None:
    db = runtime.db
    settings = runtime.settings
    if db is None or not settings.owner_user_id:
        return
    if not _truthy(db.kv_get("config:weekly")) or not _personal_updates_on():
        if db.find_recurring("weekly", settings.owner_user_id):
            db.cancel_reminders_by_kind("weekly")
        return
    if db.find_recurring("weekly", settings.owner_user_id):
        return
    when = str(db.kv_get("config:weekly_time") or "mon 09:00").strip()
    parsed = parse_when(f"weekly {when} weekly recap", tz=tzinfo())
    if not parsed:
        logger.warning("invalid weekly recap time %r", when)
        return
    reminder = create_reminder(
        db,
        settings,
        user_id=settings.owner_user_id,
        target=dm_target(settings.owner_user_id),
        parsed=parsed,
        text="weekly recap",
        tz=tzinfo(),
        kind="weekly",
    )
    if reminder:
        logger.info("weekly recap scheduled for %s", when)




def _shift_hhmm(value: str, delta_minutes: int) -> str:
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except (TypeError, ValueError):
        return "00:00"
    total = (hour * 60 + minute + delta_minutes) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


async def _tick() -> None:
    now = datetime.now(tzinfo())
    if runtime.db is not None:
        for task in runtime.db.due_scheduled_tasks(now.timestamp()):
            following = next_occurrence(task.get("recurrence"), now, tzinfo())
            runtime.db.advance_scheduled_task(
                int(task["id"]), following.timestamp() if following else None
            )
            job = asyncio.create_task(
                ai_tasks.run_scheduled_task(task), name=f"nugget-task-{task['id']}"
            )
            _scheduled_jobs.add(job)
            job.add_done_callback(_scheduled_jobs.discard)
    for reminder in runtime.db.due_reminders(now):
        recurrence = reminder.get("recurrence")
        following = next_occurrence(recurrence, now, tzinfo()) if recurrence else None
        # advance first, so a crash mid-send never double-fires the same reminder
        runtime.db.advance_reminder(reminder["id"], following)
        try:
            await _deliver(reminder)
        except Exception as exc:  # noqa: BLE001
            logger.warning("reminder %s failed: %s", reminder["id"], exc)
            if not recurrence:
                runtime.db.finish_reminder(reminder["id"], str(exc)[:500])


async def _deliver(reminder: dict) -> None:
    client = runtime.client
    if client is None:
        return
    if reminder.get("kind") == "recap_public":
        target = reminder.get("target") or recaps.recap_channel_id()
        if not target or (runtime.db and (runtime.db.kv_get("config:recaps") == "false" or runtime.db.kv_get(f"config:recaps:{target}") == "false")):
            logger.info("skipped recap_public: recaps disabled")
            return
        await recaps.post_public_prompt(client, target_channel=target)
        logger.info("delivered daily recap prompt to %s", target)
        return
    if reminder.get("kind") == "recap_reminder":
        if runtime.db and runtime.db.kv_get("config:recaps") == "false":
            logger.info("skipped recap_reminder: recaps disabled via config")
            return
        if not _personal_updates_on():
            logger.info("skipped recap_reminder: personal updates disabled")
            return
    if reminder.get("kind") in {"wrapup", "morning", "sky", "weekly"}:
        if not _personal_updates_on():
            logger.info("skipped %s: personal updates disabled", reminder.get("kind"))
            return
        enabled_key = {
            "wrapup": "wrapup",
            "morning": "morning",
            "sky": "sky",
            "weekly": "weekly",
        }[reminder.get("kind")]
        if runtime.db is not None and not _truthy(
            runtime.db.kv_get(f"config:{enabled_key}")
        ):
            logger.info("skipped %s: disabled via config", reminder.get("kind"))
            return
        try:
            if reminder.get("kind") == "wrapup":
                text = await wrapup.build_wrapup()
            elif reminder.get("kind") == "morning":
                text = await morning.build_morning()
            elif reminder.get("kind") == "weekly":
                text = await weekly.build_weekly()
            else:
                text = await sky.build_sky()
        except Exception:  # noqa: BLE001
            logger.exception("%s build failed", reminder.get("kind"))
            return
        if not text:
            logger.info("skipped %s: nothing to say", reminder.get("kind"))
            return
    elif reminder.get("kind") == "digest":
        if runtime.db and runtime.db.kv_get("config:daily_digest") == "false":
            logger.info("skipped digest: daily digest disabled via config")
            return
        if not _personal_updates_on():
            logger.info("skipped digest: personal updates disabled")
            return
        text = build_digest(runtime.db, runtime.settings, tzinfo())
    else:
        text = reminder["text"]

    target = reminder["target"]
    if target.startswith("dm:"):
        # DMs follow the identity the owner actually talks to: Boi when the
        # assistant account is configured, the bot app otherwise. Falling back
        # keeps reminders working if the user token loses chat:write.
        dm_client = runtime.user_client or client
        sent = await post(dm_client, target[3:], text)
        if not sent and dm_client is not client:
            await post(client, target[3:], text)
    else:
        await post(client, target, text)
    logger.info("delivered reminder %s to %s", reminder["id"], target)
