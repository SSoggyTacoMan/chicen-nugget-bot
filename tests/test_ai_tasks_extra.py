import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import ai_tasks
from bot.runtime import runtime
from bot.utils.tz import tzinfo


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "ai_tasks_extra.db"))
    db.init()
    return db


def _settings(**overrides):
    values = {"owner_user_id": "U_OWNER"}
    values.update(overrides)
    return SimpleNamespace(**values)


def _task(db, **overrides):
    values = {
        "user_id": "U1",
        "channel_id": "C1",
        "thread_ts": None,
        "prompt": "do it",
        "next_run": (datetime.now(tzinfo()) + timedelta(hours=1)).timestamp(),
        "recurrence": None,
    }
    values.update(overrides)
    task_id = db.add_scheduled_task(**values)
    return db.scheduled_task(task_id)


def test_create_task_rejects_bad_time_empty_prompt_and_missing_db():
    old = runtime.db
    runtime.db = None
    try:
        task, error = ai_tasks.create_task(
            user_id="U1",
            channel_id="C1",
            thread_ts=None,
            when_text="nonsense",
            prompt="do it",
        )
        assert task is None
        assert "couldn't read that time" in error

        task, error = ai_tasks.create_task(
            user_id="U1",
            channel_id="C1",
            thread_ts=None,
            when_text="in 2h",
            prompt="  ",
        )
        assert task is None
        assert "prompt is empty" in error

        task, error = ai_tasks.create_task(
            user_id="U1",
            channel_id="C1",
            thread_ts=None,
            when_text="in 2h",
            prompt="do it",
        )
        assert task is None
        assert "database isn't ready" in error
    finally:
        runtime.db = old


def test_run_scheduled_task_is_a_no_op_without_runtime_pieces(tmp_path):
    old = (runtime.db, runtime.agent, runtime.client)
    try:
        runtime.db = None
        asyncio.run(ai_tasks.run_scheduled_task({"id": 1}))

        runtime.db = _db(tmp_path)
        runtime.agent = None
        asyncio.run(ai_tasks.run_scheduled_task({"id": 1}))

        runtime.agent = SimpleNamespace(reply=AsyncMock())
        runtime.client = None
        asyncio.run(ai_tasks.run_scheduled_task({"id": 1}))
    finally:
        runtime.db, runtime.agent, runtime.client = old


def test_run_scheduled_task_records_no_reply(tmp_path):
    db = _db(tmp_path)
    task = _task(db)
    old = (runtime.db, runtime.agent, runtime.client)
    runtime.db = db
    runtime.agent = SimpleNamespace(reply=AsyncMock(return_value="[NO_REPLY]"))
    runtime.client = AsyncMock()
    try:
        asyncio.run(ai_tasks.run_scheduled_task(task))
        assert db.scheduled_task(task["id"])["last_result"] == "no reply"
    finally:
        runtime.db, runtime.agent, runtime.client = old


def test_run_scheduled_task_records_slack_post_failure(tmp_path, monkeypatch):
    db = _db(tmp_path)
    task = _task(db)
    old = (runtime.db, runtime.agent, runtime.client)
    runtime.db = db
    runtime.agent = SimpleNamespace(reply=AsyncMock(return_value="the answer"))
    runtime.client = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
    try:
        with patch("bot.features.agent._post_chunks", AsyncMock(return_value=[])):
            asyncio.run(ai_tasks.run_scheduled_task(task))
        assert "slack did not accept" in db.scheduled_task(task["id"])["last_result"]
        assert "did not accept the reply" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.agent, runtime.client = old


def test_run_scheduled_task_records_agent_errors(tmp_path, monkeypatch):
    db = _db(tmp_path)
    task = _task(db)
    old = (runtime.db, runtime.agent, runtime.client)
    runtime.db = db
    runtime.agent = SimpleNamespace(reply=AsyncMock(side_effect=RuntimeError("boom")))
    runtime.client = AsyncMock()
    ephemeral = AsyncMock()
    monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
    try:
        asyncio.run(ai_tasks.run_scheduled_task(task))
        assert "failed: boom" in db.scheduled_task(task["id"])["last_result"]
        assert "failed: boom" in ephemeral.await_args.args[3]

        # A failure to report the failure must not escape the scheduler.
        ephemeral.side_effect = RuntimeError("slack down")
        asyncio.run(ai_tasks.run_scheduled_task(task))
    finally:
        runtime.db, runtime.agent, runtime.client = old


def test_task_command_checks_owner_and_database(tmp_path, monkeypatch):
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = _db(tmp_path), _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1", "text": "list"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        runtime.db = None
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "list"},
                SimpleNamespace(),
            )
        )
        assert "database isn't ready" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_task_command_lists_empty_and_existing_tasks(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "list"},
                SimpleNamespace(),
            )
        )
        assert "no scheduled AI tasks" in ephemeral.await_args.args[3]

        task = _task(db, user_id="U_OWNER", prompt="summarize the channel")
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "list"},
                SimpleNamespace(),
            )
        )
        text = ephemeral.await_args.args[3]
        assert f"`#{task['id']}`" in text
        assert "summarize the channel" in text
    finally:
        runtime.db, runtime.settings = old


def test_task_command_add_validates_time_and_prompt(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "add nonsense"},
                SimpleNamespace(),
            )
        )
        assert "use `/nugget aitask add" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_task_command_remove_pause_resume_and_run(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
        task = _task(db, user_id="U_OWNER", recurrence="every:60")

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "pause nope"},
                SimpleNamespace(),
            )
        )
        assert "use `/nugget aitask pause <id>`" in ephemeral.await_args.args[3]

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "pause 999"},
                SimpleNamespace(),
            )
        )
        assert "no task with that id" in ephemeral.await_args.args[3]

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": f"pause {task['id']}"},
                SimpleNamespace(),
            )
        )
        assert db.scheduled_task(task["id"])["enabled"] == 0
        assert "paused" in ephemeral.await_args.args[3]

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": f"resume {task['id']}"},
                SimpleNamespace(),
            )
        )
        assert db.scheduled_task(task["id"])["enabled"] == 1

        run = AsyncMock()
        monkeypatch.setattr(ai_tasks, "run_scheduled_task", run)
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": f"run {task['id']}"},
                SimpleNamespace(),
            )
        )
        run.assert_awaited_once()
        assert "ran task" in ephemeral.await_args.args[3]

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": f"wat {task['id']}"},
                SimpleNamespace(),
            )
        )
        assert "task commands:" in ephemeral.await_args.args[3]

        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": f"remove {task['id']}"},
                SimpleNamespace(),
            )
        )
        assert db.scheduled_task(task["id"]) is None
        assert "removed task" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_task_list_escapes_prompt_text(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.add_scheduled_task(
            user_id="U_OWNER",
            channel_id="D1",
            thread_ts=None,
            prompt="ping <@U999> and <!channel> please",
            next_run=(datetime.now(tzinfo()) + timedelta(hours=1)).timestamp(),
            recurrence=None,
        )
        ephemeral = AsyncMock()
        monkeypatch.setattr(ai_tasks, "post_ephemeral", ephemeral)
        asyncio.run(
            ai_tasks.cmd_task(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1", "text": "list"},
                SimpleNamespace(),
            )
        )
        out = ephemeral.await_args.args[3]
        assert "<@U999>" not in out and "<!channel>" not in out
        assert "&lt;@U999&gt;" in out and "&lt;!channel&gt;" in out
    finally:
        runtime.db, runtime.settings = old
