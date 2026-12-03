import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot.db import Database
from bot.features import ai_tasks
from bot.runtime import runtime
from bot.utils.tz import tzinfo


def _db(tmp_path):
    db = Database(str(tmp_path / "tasks.db"))
    db.init()
    return db


def test_scheduled_task_db_lifecycle(tmp_path):
    db = _db(tmp_path)
    task_id = db.add_scheduled_task(
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        prompt="summarize",
        next_run=(datetime.now(tzinfo()) - timedelta(minutes=1)).timestamp(),
        recurrence="daily:09:00",
    )
    assert db.due_scheduled_tasks(datetime.now(tzinfo()).timestamp())[0]["id"] == task_id
    following = (datetime.now(tzinfo()) + timedelta(days=1)).timestamp()
    db.advance_scheduled_task(task_id, following)
    assert db.due_scheduled_tasks(datetime.now(tzinfo()).timestamp()) == []
    assert db.scheduled_task(task_id)["next_run"] == following
    assert db.delete_scheduled_task(task_id) is True


def test_create_task_parses_recurrence(tmp_path):
    db = _db(tmp_path)
    settings = SimpleNamespace(owner_user_id="U1")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        task, error = ai_tasks.create_task(
            user_id="U1",
            channel_id="C1",
            thread_ts="1.1",
            when_text="daily 09:00",
            prompt="check things",
        )
        assert error == ""
        assert task["recurrence"] == "daily:09:00"
        assert task["thread_ts"] == "1.1"
        assert db.scheduled_tasks("U1")[0]["prompt"] == "check things"
    finally:
        runtime.db, runtime.settings = old


def test_run_scheduled_task_posts_the_answer(tmp_path):
    async def main():
        db = _db(tmp_path)
        task_id = db.add_scheduled_task(
            user_id="U1",
            channel_id="C1",
            thread_ts="1.1",
            prompt="do it",
            next_run=(datetime.now(tzinfo()) + timedelta(hours=1)).timestamp(),
            recurrence=None,
        )
        task = db.scheduled_task(task_id)
        agent = SimpleNamespace(reply=AsyncMock(return_value="the answer"))
        client = AsyncMock()
        settings = SimpleNamespace(owner_user_id="U1")
        old = (runtime.db, runtime.settings, runtime.agent, runtime.client)
        runtime.db, runtime.settings, runtime.agent, runtime.client = db, settings, agent, client
        try:
            with patch("bot.features.agent._post_chunks", AsyncMock(return_value=["2.2"])):
                await ai_tasks.run_scheduled_task(task)
            agent.reply.assert_awaited_once()
            assert db.scheduled_task(task_id)["last_result"] == "the answer"
        finally:
            runtime.db, runtime.settings, runtime.agent, runtime.client = old

    asyncio.run(main())


def test_task_command_add_and_list(tmp_path):
    db = _db(tmp_path)
    settings = SimpleNamespace(owner_user_id="U_OWNER")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {
                    "user_id": "U_OWNER",
                    "channel_id": "D1",
                    "thread_ts": "",
                    "text": "add in 2h check the deploy",
                },
                client,
            )
        )
        assert "scheduled task" in client.chat_postEphemeral.await_args.kwargs["text"]
        assert "check the deploy" in db.scheduled_tasks("U_OWNER")[0]["prompt"]
    finally:
        runtime.db, runtime.settings = old
