import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import anchors
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "anchors.db"))
    db.init()
    return db


def _settings():
    settings = MagicMock()
    settings.owner_user_id = "U_OWNER"
    settings.admin_channel_id = "C_ADMIN"
    settings.is_admin.side_effect = lambda user: user in {"U_ADMIN", "U_ADMIN2"}
    return settings


def _client():
    client = AsyncMock()
    client.chat_postMessage.return_value = SimpleNamespace(data={"ts": "2.2"})
    return client


def _reset():
    anchors._last_repost.clear()
    for task in list(anchors._repost_tasks.values()):
        task.cancel()
    anchors._repost_tasks.clear()


def test_anchor_db_and_approvals(tmp_path):
    db = _db(tmp_path)
    db.upsert_anchor("C1", "read me", updated_by="U1")
    assert db.anchor("C1")["text"] == "read me"
    proposal = db.create_anchor_proposal("C1", "new", "U1", None)
    assert db.approve_anchor_proposal(proposal, "U1") is True
    assert db.approve_anchor_proposal(proposal, "U1") is False
    assert db.anchor_approval_count(proposal) == 1
    assert db.anchor_approvers(proposal) == ["U1"]
    db.decide_anchor_proposal(proposal, "applied", "U1")
    assert db.anchor_proposal(proposal)["status"] == "applied"
    assert db.delete_anchor("C1") is True
    assert db.anchor("C1") is None


def test_propose_needs_a_second_approval_then_applies(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            command = {
                "user_id": "U_ADMIN",
                "channel_id": "C_ADMIN",
                "text": "propose <#C0123456789|help> read this first",
            }
            await anchors.cmd_anchor(AsyncMock(), command, client)
            proposal = db.pending_anchor_proposal("C0123456789")
            assert proposal is not None
            assert db.anchor_approval_count(proposal["id"]) == 1
            assert db.anchor("C0123456789") is None
            assert client.chat_postMessage.await_count >= 1

            second = {
                "user_id": "U_ADMIN2",
                "channel_id": "C_ADMIN",
                "text": f"approve {proposal['id']}",
            }
            await anchors.cmd_anchor(AsyncMock(), second, client)
            applied = db.anchor("C0123456789")
            assert applied["text"] == "read this first"
            assert applied["message_ts"] == "2.2"
            assert db.anchor_proposal(proposal["id"])["status"] == "applied"
            client.pins_add.assert_awaited()
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_failed_anchor_post_leaves_the_stored_text_alone(tmp_path):
    db = _db(tmp_path)
    db.upsert_anchor("C1", "old text", updated_by="U1")
    db.set_anchor_message("C1", "1.1")
    client = _client()
    client.chat_postMessage.return_value = None
    old_db = runtime.db
    runtime.db = db
    try:
        ok, message = asyncio.run(
            anchors._apply(
                client,
                {"id": 1, "channel_id": "C1", "text": "new text", "proposed_by": "U1"},
                applied_by="U1",
            )
        )
    finally:
        runtime.db = old_db
    assert ok is False
    assert "old one is untouched" in message
    assert db.anchor("C1")["text"] == "old text"
    assert db.anchor("C1")["message_ts"] == "1.1"


def test_deny_changes_nothing(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            pid = db.create_anchor_proposal("C1", "new", "U_ADMIN", None)
            db.approve_anchor_proposal(pid, "U_ADMIN")
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN2", "channel_id": "C_ADMIN", "text": f"deny {pid}"},
                client,
            )
            assert db.anchor("C1") is None
            assert db.anchor_proposal(pid)["status"] == "denied"
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_expiry_sweep_marks_stale_anchor_proposals(tmp_path):
    db = _db(tmp_path)
    pid = db.create_anchor_proposal("C1", "new", "U1", "2000-01-01T00:00:00+00:00")
    assert db.expire_anchor_proposals() == 1
    assert db.anchor_proposal(pid)["status"] == "expired"


def test_expired_proposal_is_not_applied(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            pid = db.create_anchor_proposal("C1", "new", "U_ADMIN", "2000-01-01T00:00:00+00:00")
            db.approve_anchor_proposal(pid, "U_ADMIN")
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN2", "channel_id": "C_ADMIN", "text": f"approve {pid}"},
                client,
            )
            assert db.anchor("C1") is None
            assert db.anchor_proposal(pid)["status"] == "expired"
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_repost_posts_before_deleting_the_old_copy(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        db.upsert_anchor("C1", "read me", message_ts="1.1", updated_by="U1")
        db.set_anchor_message("C1", "1.1")
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            await anchors._repost("C1", client)
            assert db.anchor("C1")["message_ts"] == "2.2"
            client.chat_postMessage.assert_awaited()
            client.pins_add.assert_awaited()
            client.chat_delete.assert_awaited_once()
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_message_hook_ignores_threads_and_bots(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        db.upsert_anchor("C1", "read me", message_ts="1.1")
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            await anchors.on_anchor_message(
                {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0"},
                client,
            )
            assert anchors._repost_tasks == {}

            await anchors.on_anchor_message(
                {"channel": "C1", "user": "U1", "ts": "2.0", "bot_id": "B1"},
                client,
            )
            assert anchors._repost_tasks == {}

            await anchors.on_anchor_message(
                {"channel": "C1", "user": "U1", "ts": "2.0", "text": "hi"},
                client,
            )
            assert "C1" in anchors._repost_tasks
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_prune_tracking_bounds_locks_and_repost_stamps():
    import asyncio
    import time as _time

    from bot.features import anchors

    anchors._apply_locks.clear()
    anchors._last_repost.clear()
    now = _time.monotonic()
    for i in range(anchors._APPLY_LOCK_MAX + 50):
        anchors._apply_locks[i] = asyncio.Lock()
    anchors._last_repost["old"] = now - anchors._LAST_REPOST_TTL - 10
    anchors._last_repost["new"] = now
    anchors._prune_tracking(now)
    assert len(anchors._apply_locks) <= anchors._APPLY_LOCK_MAX
    assert "old" not in anchors._last_repost
    assert "new" in anchors._last_repost


def test_duplicate_approval_retries_pending_apply(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            pid = db.create_anchor_proposal("C1", "new text", "U_ADMIN", None)
            db.approve_anchor_proposal(pid, "U_ADMIN")
            db.approve_anchor_proposal(pid, "U_ADMIN2")
            assert db.anchor("C1") is None
            ok, message = await anchors.approve_proposal(client, pid, "U_ADMIN")
            assert ok is True
            assert "anchor updated in <#C1>" in message
            assert db.anchor("C1")["text"] == "new text"
            assert db.anchor_proposal(pid)["status"] == "applied"
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_anchor_cleanup_failure_keeps_reference_and_already_missing_succeeds(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            db.upsert_anchor("C1", "old", message_ts="1.1", updated_by="U1")
            db.set_anchor_message("C1", "1.1")
            client.chat_delete.side_effect = RuntimeError("missing_scope")
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C_ADMIN", "text": "remove <#C1>"},
                client,
            )
            assert db.anchor("C1") is not None

            client.chat_delete.side_effect = RuntimeError("message_not_found")
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C_ADMIN", "text": "remove <#C1>"},
                client,
            )
            assert db.anchor("C1") is None
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_deny_helper_rechecks_status_under_lock(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            pid = db.create_anchor_proposal("C1", "new", "U_ADMIN", None)
            db.decide_anchor_proposal(pid, "applied", "U_ADMIN")
            ok, message = await anchors.deny_proposal(client, pid, "U_ADMIN2")
            assert ok is False
            assert "not pending" in message
            assert db.anchor_proposal(pid)["status"] == "applied"
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_anchor_without_stored_message_reference_can_be_removed(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            db.upsert_anchor("C1", "legacy", updated_by="U1")
            ok, status = await anchors._remove_message(client, db.anchor("C1"))
            assert ok is True and status == "already_missing"
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C_ADMIN", "text": "remove <#C1>"},
                client,
            )
            assert db.anchor("C1") is None
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())


def test_anchor_off_failure_still_stops_reposts(tmp_path):
    async def main():
        _reset()
        db = _db(tmp_path)
        settings = _settings()
        client = _client()
        old = (runtime.db, runtime.settings)
        runtime.db, runtime.settings = db, settings
        try:
            db.upsert_anchor("C1", "old", message_ts="1.1", updated_by="U1")
            db.set_anchor_message("C1", "1.1")
            client.chat_delete.side_effect = RuntimeError("missing_scope")
            await anchors.cmd_anchor(
                AsyncMock(),
                {"user_id": "U_ADMIN", "channel_id": "C_ADMIN", "text": "off <#C1>"},
                client,
            )
            anchor = db.anchor("C1")
            assert anchor is not None
            assert anchor["enabled"] == 0
        finally:
            runtime.db, runtime.settings = old
            _reset()

    asyncio.run(main())
