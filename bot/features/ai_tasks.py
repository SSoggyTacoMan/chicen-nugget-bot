"""Scheduled AI tasks: a prompt that runs the agent later.

Different from a reminder (which posts fixed text) and from `/nugget schedule`
(which posts a fixed message): a task runs a real agent turn in the channel or
thread where it was created, then posts the answer there.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from bot.ai.turns import run_turn
from bot.features.feedback import record_answer
from bot.runtime import runtime
from bot.slack_api import post_ephemeral
from bot.utils.text import escape_mrkdwn, redact_error
from bot.utils.timeparse import next_occurrence, parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)


def _parse(when_text: str) -> Any:
    return parse_when(when_text, tz=tzinfo(), require_rest=False)


def create_task(
    *,
    user_id: str,
    channel_id: str,
    thread_ts: str | None,
    when_text: str,
    prompt: str,
) -> tuple[dict[str, Any] | None, str]:
    parsed = _parse(when_text)
    if parsed is None:
        return None, "i couldn't read that time. try 'in 2h', 'tomorrow 09:00', 'daily 09:00' or 'weekly mon 18:00'."
    prompt = (prompt or "").strip()
    if not prompt:
        return None, "the task prompt is empty."
    db = runtime.db
    if db is None:
        return None, "the database isn't ready."
    task_id = db.add_scheduled_task(
        user_id=user_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
        prompt=prompt[:6000],
        next_run=parsed.when.timestamp(),
        recurrence=parsed.recurrence,
    )
    return db.scheduled_task(task_id), ""


async def run_scheduled_task(task: dict[str, Any]) -> None:
    db = runtime.db
    if db is None:
        return
    agent = runtime.agent
    if agent is None:
        return
    channel = str(task.get("channel_id") or "")
    thread_ts = task.get("thread_ts")
    is_dm = channel.startswith("D")
    conversation = (
        f"dm:{task['user_id']}"
        if is_dm
        else f"ch:{channel}:{thread_ts or task['id']}"
    )
    client = runtime.user_client if is_dm and runtime.user_client else runtime.client
    if client is None:
        return
    meta: dict[str, Any] = {}
    try:
        async with runtime.lock(conversation):
            answer = await run_turn(
                conversation,
                agent.reply(
                    conversation=conversation,
                    user_id=str(task["user_id"]),
                    text=str(task["prompt"]),
                    channel_id=channel,
                    thread_ts=str(thread_ts) if thread_ts else None,
                    is_dm=is_dm,
                    trigger="scheduled",
                    client=client,
                    public_veto=not is_dm,
                    safety_review=not is_dm,
                    meta=meta,
                ),
                user_id=str(task["user_id"]),
                channel_id=channel,
                thread_ts=str(thread_ts) if thread_ts else None,
            )
        if answer and answer.strip() not in {"[NO_REPLY]", "NO_REPLY"}:
            from bot.features.agent import _post_chunks

            sent = await _post_chunks(
                client, channel, answer, thread_ts=str(thread_ts) if thread_ts else None
            )
            if sent:
                record_answer(
                    db,
                    message_ts=sent[0],
                    channel_id=channel,
                    thread_ts=str(thread_ts) if thread_ts else None,
                    meta=meta,
                )
                db.finish_scheduled_task(int(task["id"]), answer[:4000])
            else:
                db.finish_scheduled_task(
                    int(task["id"]), "failed: slack did not accept the reply"
                )
                await post_ephemeral(
                    client,
                    channel,
                    str(task["user_id"]),
                    f"scheduled task #{task['id']} ran, but slack did not accept the reply.",
                )
        else:
            db.finish_scheduled_task(int(task["id"]), "no reply")
    except Exception as exc:  # noqa: BLE001 - one task must not stop the scheduler
        logger.exception("scheduled task %s failed", task.get("id"))
        db.finish_scheduled_task(int(task["id"]), f"failed: {redact_error(str(exc))}")
        try:
            await post_ephemeral(
                client,
                channel,
                str(task["user_id"]),
                f"scheduled task #{task['id']} failed: {escape_mrkdwn(redact_error(str(exc)))}",
            )
        except Exception:  # noqa: BLE001
            pass


async def cmd_task(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user_id = command.get("user_id") or ""
    channel_id = command.get("channel_id") or user_id
    if user_id != settings.owner_user_id:
        await post_ephemeral(client, channel_id, user_id, "only the owner can schedule AI tasks.")
        return
    db = runtime.db
    if db is None:
        await post_ephemeral(client, channel_id, user_id, "the database isn't ready.")
        return
    text = (command.get("text") or "").strip()
    action, _, rest = text.partition(" ")
    action = (action or "list").lower()
    rest = rest.strip()

    if action in {"list", "show", ""}:
        tasks = db.scheduled_tasks(user_id)
        if not tasks:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "no scheduled AI tasks. add one with `/nugget aitask add daily 09:00 summarize #general`.",
            )
            return
        lines = ["*scheduled AI tasks*"]
        for task in tasks:
            when = datetime.fromtimestamp(float(task["next_run"]), tzinfo()).strftime("%a %d %b %H:%M")
            state = "" if task.get("enabled") else " · paused"
            prompt = escape_mrkdwn(" ".join(str(task.get("prompt") or "").split())[:100])
            lines.append(f"• `#{task['id']}` {when}{state} · {prompt}")
        await post_ephemeral(client, channel_id, user_id, "\n".join(lines))
        return

    if action == "add":
        parsed = parse_when(rest, tz=tzinfo())
        if parsed is None:
            await post_ephemeral(
                client,
                channel_id,
                user_id,
                "use `/nugget aitask add <when> <prompt>`, e.g. `add daily 09:00 summarize #general`.",
            )
            return
        task, error = create_task(
            user_id=user_id,
            channel_id=channel_id,
            thread_ts=command.get("thread_ts") or None,
            when_text=parsed.matched,
            prompt=parsed.rest,
        )
        if error:
            await post_ephemeral(client, channel_id, user_id, error)
            return
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            f"scheduled task `#{task['id']}` for {datetime.fromtimestamp(task['next_run'], tzinfo()).strftime('%a %d %b %H:%M')}.",
        )
        return

    try:
        task_id = int(rest.split()[0])
    except (IndexError, ValueError):
        await post_ephemeral(client, channel_id, user_id, f"use `/nugget aitask {action} <id>`.")
        return
    task = db.scheduled_task(task_id)
    if task is None or task.get("user_id") != user_id:
        await post_ephemeral(client, channel_id, user_id, "no task with that id.")
        return
    if action in {"remove", "rm", "delete"}:
        db.delete_scheduled_task(task_id, user_id)
        await post_ephemeral(client, channel_id, user_id, f"removed task `#{task_id}`.")
    elif action in {"pause", "resume"}:
        db.set_scheduled_task_enabled(task_id, action == "resume")
        await post_ephemeral(client, channel_id, user_id, f"task `#{task_id}` is {action}d.")
    elif action == "run":
        following = next_occurrence(
            task.get("recurrence"), datetime.now(tzinfo()), tzinfo()
        )
        db.advance_scheduled_task(task_id, following.timestamp() if following else None)
        await run_scheduled_task(task)
        await post_ephemeral(client, channel_id, user_id, f"ran task `#{task_id}`.")
    else:
        await post_ephemeral(
            client,
            channel_id,
            user_id,
            "task commands: `list`, `add <when> <prompt>`, `pause <id>`, `resume <id>`, `run <id>`, `remove <id>`.",
        )


__all__ = ["cmd_task", "create_task", "run_scheduled_task"]
