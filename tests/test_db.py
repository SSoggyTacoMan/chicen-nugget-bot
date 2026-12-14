from datetime import datetime, timedelta, timezone

from bot.db import Database


def make_db(tmp_path):
    db = Database(tmp_path / "test.db")
    db.init()
    return db


def test_members_and_stats(tmp_path):
    db = make_db(tmp_path)
    db.record_join("U1", "alice", "C1")
    db.record_join("U1", "alice", "C1")
    db.record_join("U2", "bob", "C1")
    db.record_leave("U2", "C1")

    member = db.member("U1")
    assert member["joins"] == 2
    assert db.was_welcomed("U1") is False
    db.mark_welcomed("U1")
    assert db.was_welcomed("U1") is True

    stats = db.stats()
    assert stats["members"] == 2
    assert stats["joins_24h"] == 3
    assert stats["leaves_24h"] == 1


def test_access_requests(tmp_path):
    db = make_db(tmp_path)
    request_id = db.create_access_request("U1", "let me in")
    assert db.pending_access_for_user("U1")["id"] == request_id
    assert len(db.pending_access()) == 1

    db.decide_access(request_id, "approved", "Uowner")
    assert db.pending_access_for_user("U1") is None
    assert db.access_counts()["approved"] == 1
    assert db.access_request(request_id)["status"] == "approved"


def test_reminders(tmp_path):
    db = make_db(tmp_path)
    now = datetime.now(timezone.utc)
    reminder_id = db.add_reminder(
        user_id="U1",
        target="dm:U1",
        text="stretch",
        next_run=now - timedelta(minutes=1),
        recurrence="every:10",
    )
    due = db.due_reminders(now)
    assert [row["id"] for row in due] == [reminder_id]
    db.advance_reminder(reminder_id, now + timedelta(minutes=10))
    assert db.due_reminders(now) == []
    assert len(db.list_reminders("U1")) == 1
    assert db.cancel_reminder(reminder_id) is True
    assert db.list_reminders("U1") == []


def test_polls(tmp_path):
    db = make_db(tmp_path)
    db.create_poll("abc123", "C1", "lunch?", ["pizza", "tacos"], "U1")
    db.vote_poll("abc123", "U1", 0)
    db.vote_poll("abc123", "U2", 1)
    db.vote_poll("abc123", "U3", 1)
    counts, total = db.poll_counts("abc123")
    assert counts == [1, 2]
    assert total == 3

    db.vote_poll("abc123", "U1", 1)
    counts, total = db.poll_counts("abc123")
    assert counts == [0, 3]
    db.unvote_poll("abc123", "U1")
    counts, total = db.poll_counts("abc123")
    assert counts == [0, 2]
    assert total == 2


def test_threads_and_kv(tmp_path):
    db = make_db(tmp_path)
    assert db.is_thread("C1", "123.456") is False
    assert db.thread_owner("C1", "123.456") is None

    db.mark_thread("C1", "123.456", owner="bot")
    assert db.is_thread("C1", "123.456") is True
    assert db.is_thread("C1", "123.456", owner="bot") is True
    assert db.is_thread("C1", "123.456", owner="user") is False
    assert db.thread_owner("C1", "123.456") == "bot"

    # Threads can belong to both identities; the last speaker doesn't evict.
    db.mark_thread("C1", "123.456", owner="user")
    assert db.is_thread("C1", "123.456", owner="user") is True
    assert db.is_thread("C1", "123.456", owner="bot") is True
    assert db.thread_owner("C1", "123.456") == "bot,user"
    assert db.thread_owners("C1", "123.456") == {"bot", "user"}

    # Re-marking is idempotent.
    db.mark_thread("C1", "123.456", owner="user")
    assert db.thread_owner("C1", "123.456") == "bot,user"

    db.kv_set("k", "v")
    assert db.kv_get("k") == "v"


def test_clear_ai_history(tmp_path):
    db = make_db(tmp_path)
    db.add_message("dm:U1", "user", "U1", "hello")
    db.add_message("dm:U1", "assistant", "B1", "hi")
    db.add_message("ch:C1:111", "user", "U1", "thread one")
    db.add_message("ch:C1:222", "user", "U1", "thread two")
    db.add_message("ch:C2:333", "user", "U1", "other channel")

    assert db.clear_history("dm:U1") == 2
    assert db.history("dm:U1", 10) == []
    assert db.clear_history_prefix("ch:C1:") == 2
    assert db.history("ch:C1:111", 10) == []
    assert db.history("ch:C2:333", 10)


def test_delete_recent_and_matching_messages(tmp_path):
    db = make_db(tmp_path)
    first = db.add_message("dm:U1", "user", "U1", "hello")
    db.add_message("dm:U1", "assistant", "B1", "hi")
    db.add_message("dm:U1", "user", "U1", "secret project x")
    db.add_message("dm:U1", "assistant", "B1", "noted")
    db.add_message("ch:C1:111", "user", "U1", "secret project x elsewhere")

    db.add_memory_vector(first, "dm:U1", "user", "U1", "hello", "m", [1.0, 0.0])

    # "forget the last 10" should not count the request itself.
    db.add_message("dm:U2", "user", "U2", "old")
    db.add_message("dm:U2", "assistant", "B1", "answer")
    db.add_message("dm:U2", "user", "U2", "forget the last 1 message")
    assert (
        db.delete_recent_messages("dm:U2", 1, exclude_newest_user=True) == 1
    )
    assert [row["text"] for row in db.history("dm:U2", 10)] == [
        "old",
        "forget the last 1 message",
    ]

    assert db.delete_recent_messages("dm:U1", 2) == 2
    assert [row["text"] for row in db.history("dm:U1", 10)] == [
        "hello",
        "hi",
    ]
    assert db.count_memory_vectors("m") == 1
    db.add_message("dm:U1", "user", "U1", "secret project x later")
    assert db.delete_messages_matching("secret project", "ch:C1:111") == 1
    assert db.history("ch:C1:111", 10) == []
    assert db.delete_messages_matching("secret project") == 1
    assert [row["text"] for row in db.history("dm:U1", 10)] == ["hello", "hi"]
    assert db.count_memory_vectors("m") == 1


def test_memory_vectors_require_a_live_message(tmp_path):
    db = make_db(tmp_path)
    message_id = db.add_message("dm:U1", "user", "U1", "deploy secret")
    db.clear_history("dm:U1")

    assert (
        db.add_memory_vector(
            message_id, "dm:U1", "user", "U1", "deploy secret", "m", [1.0, 0.0]
        )
        == 0
    )
    assert db.count_memory_vectors("m") == 0


def test_search_memory_skips_orphan_vectors(tmp_path):
    db = make_db(tmp_path)
    message_id = db.add_message("dm:U1", "user", "U1", "deploy secret")
    assert (
        db.add_memory_vector(
            message_id, "dm:U1", "user", "U1", "deploy secret", "m", [1.0, 0.0]
        )
        == 1
    )

    # Simulate an old crash/race that left the vector behind.
    db._execute("DELETE FROM messages WHERE id = ?", (message_id,))
    assert db.search_memory_vectors("m", [1.0, 0.0]) == []


def test_notes_crud_and_matching(tmp_path):
    db = make_db(tmp_path)
    id1 = db.add_note("U1", "likes chocolate")
    id2 = db.add_note("U1", "[rules] don't ping on weekends")
    id3 = db.add_note("U2", "prefers email")

    assert db.get_note(id1)["text"] == "likes chocolate"
    assert db.get_note(999) is None

    u1_notes = db.user_notes("U1")
    assert len(u1_notes) == 2
    assert u1_notes[0]["id"] == id2

    assert db.delete_note(id1, user_id="U2") is False
    assert db.delete_note(id1, user_id="U1") is True
    assert db.get_note(id1) is None

    deleted = db.delete_notes_matching("rules")
    assert deleted == 1
    assert db.get_note(id2) is None
    assert db.get_note(id3) is not None


def test_prune_workflows_removes_only_old_terminal_rows(tmp_path):
    db = make_db(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(days=90)
    old_iso = old.isoformat(timespec="seconds")
    old_ts = old.timestamp()

    done_reminder = db.add_reminder(
        user_id="U1",
        target="dm:U1",
        text="old",
        next_run=old,
        recurrence=None,
    )
    db.advance_reminder(done_reminder, None)
    db._execute(
        "UPDATE reminders SET last_run = ? WHERE id = ?", (old_ts, done_reminder)
    )
    live_reminder = db.add_reminder(
        user_id="U1",
        target="dm:U1",
        text="still pending",
        next_run=datetime.now(timezone.utc) + timedelta(days=1),
        recurrence=None,
    )

    task_id = db.add_scheduled_task(
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        prompt="old task",
        next_run=0,
        recurrence=None,
    )
    db.advance_scheduled_task(task_id, None)
    db._execute(
        "UPDATE scheduled_tasks SET last_run = ? WHERE id = ?", (old_ts, task_id)
    )

    token = db.create_pending_action(
        token="old-token",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        tool_name="sandbox",
        args="{}",
        summary="old action",
        expires_at=old_iso,
    )
    db.decide_pending_action(token, "denied", "U1")
    db._execute(
        "UPDATE pending_actions SET created_at = ?, decided_at = ? WHERE id = ?",
        (old_iso, old_iso, token),
    )

    proposal_id = db.create_anchor_proposal(
        "C1", "old anchor", "U1", expires_at=old_iso
    )
    db.approve_anchor_proposal(proposal_id, "U1")
    db.decide_anchor_proposal(proposal_id, "applied", "U1")
    db._execute(
        "UPDATE anchor_proposals SET created_at = ?, decided_at = ? WHERE id = ?",
        (old_iso, old_iso, proposal_id),
    )

    req_id = db.create_access_request("U1", "old request")
    db.decide_access(req_id, "denied", "U_ADMIN")
    db._execute(
        "UPDATE access_requests SET created_at = ?, decided_at = ? WHERE id = ?",
        (old_iso, old_iso, req_id),
    )
    live_req = db.create_access_request("U2", "still pending")

    db.add_ban("U9", reason="old temp ban", created_by="U_ADMIN", expires_at=old_iso)
    db.add_ban("U8", reason="perm", created_by="U_ADMIN")

    counts = db.prune_workflows(30)
    assert counts == {
        "reminders": 1,
        "scheduled_tasks": 1,
        "pending_actions": 1,
        "anchor_approvals": 1,
        "anchor_proposals": 1,
        "access_requests": 1,
        "bans": 1,
    }
    assert db.reminder(done_reminder) is None
    assert db.reminder(live_reminder) is not None
    assert db.scheduled_task(task_id) is None
    assert db.pending_action(token) is None
    assert db.anchor_proposal(proposal_id) is None
    assert db.access_request(req_id) is None
    assert db.access_request(live_req) is not None
    assert db.ban_for("U9") is None  # expired ban pruned
    assert db.ban_for("U8") is not None  # permanent ban kept


def test_optouts_are_durable(tmp_path):
    path = tmp_path / "test.db"
    db = Database(path)
    db.init()

    assert db.is_opted_out("U1") is False
    assert db.is_opted_out("") is False

    db.opt_out("U1", "asked")
    db.opt_out("U1", "asked again")  # idempotent
    assert db.is_opted_out("U1") is True
    assert db.optouts() == ["U1"]

    db.close()
    reopened = Database(path)
    reopened.init()
    assert reopened.is_opted_out("U1") is True

    assert reopened.opt_in("U1") is True
    assert reopened.is_opted_out("U1") is False
    assert reopened.opt_in("U1") is False




def test_user_content_stores_are_length_capped(tmp_path):
    db = Database(str(tmp_path / "caps.db"))
    db.init()
    from datetime import datetime, timezone

    rid = db.add_reminder(
        "U1", "dm:U1", "x" * 9000, datetime(2030, 1, 1, tzinfo=timezone.utc), None
    )
    assert len(db._one("SELECT text FROM reminders WHERE id = ?", (rid,))["text"]) == 2000

    nid = db.add_note("U1", "y" * 9000)
    assert len(db.get_note(nid)["text"]) == 4000

    fid = db.add_faq("q" * 9000, "a" * 9000)
    row = db._one("SELECT question, answer FROM faq_entries WHERE id = ?", (fid,))
    assert len(row["question"]) == 500
    assert len(row["answer"]) == 4000

    tid = db.add_scheduled_task(
        user_id="U1", channel_id="C1", thread_ts=None, prompt="p" * 9000,
        next_run=1.0, recurrence=None,
    )
    row = db._one("SELECT prompt FROM scheduled_tasks WHERE id = ?", (tid,))
    assert len(row["prompt"]) == 6000

    aid = db.create_anchor_proposal("C1", "t" * 9000, "U1", None)
    row = db.anchor_proposal(aid)
    assert len(row["text"]) == 3000

    db.set_ping_rule("C1", "S0123456789", "m" * 9000, created_by="U1")
    assert len(db.ping_rule("C1", "S0123456789")["message"]) == 1000

    db.add_snippet("n" * 9000, "b" * 9000, created_by="U" * 9000)
    row = db._one("SELECT name, body, created_by FROM snippets WHERE name = ?", ("n" * 100,))
    assert len(row["name"]) == 100
    assert len(row["body"]) == 8000
    assert len(row["created_by"]) == 100

    arid = db.create_access_request("U1", "r" * 9000)
    assert len(db.access_request(arid)["reason"]) == 2000

    db.add_dm_chat("U1", "1.0", "t" * 9000)
    row = db._one("SELECT title FROM dm_chats WHERE user_id = 'U1' AND thread_ts = '1.0'")
    assert len(row["title"]) == 300

    db.upsert_anchor("C1", "a" * 9000, updated_by="U" * 9000)
    row = db._one("SELECT text, updated_by FROM anchors WHERE channel_id = 'C1'")
    assert len(row["text"]) == 3000
    assert len(row["updated_by"]) == 100

    db.add_feedback(message_ts="1.0", channel_id="C1", thread_ts=None, user_id="U1", author_id="U2", rating=5, kind="note", body="b" * 9000, model="m" * 9000, tools=["t"] * 500)
    row = db._one("SELECT body, model, tools FROM feedback WHERE message_ts = '1.0'")
    assert len(row["body"]) == 2000
    assert len(row["model"]) == 200
    assert len(row["tools"]) == 2000

    eid = db.add_emoji_upload(name="e" * 9000, user_id="U1", channel_id="C1", message_ts="1.0", source="s" * 9000, status="st" * 9000, error="err" * 9000)
    row = db._one("SELECT name, source, status, error FROM emoji_uploads WHERE id = ?", (eid,))
    assert len(row["name"]) == 100
    assert len(row["status"]) == 50
    assert len(row["error"]) == 500

    rid = db.add_reminder(
        "U1", "dm:U1", "x" * 100, datetime(2030, 1, 1, tzinfo=timezone.utc), "r" * 9000
    )
    row = db._one("SELECT recurrence FROM reminders WHERE id = ?", (rid,))
    assert len(row["recurrence"]) == 200

    db.kv_set("k" * 9000, "v" * 200000)
    assert len(db.kv_prefix("k")[0][0]) == 200
    assert len(db.kv_get("k" * 200)) == 100000


def test_add_message_caps_row_fields(tmp_path):
    db = Database(str(tmp_path / "msg.db"))
    db.init()
    mid = db.add_message("c" * 9000, "r" * 100, "U1", "x" * 50000)
    row = db._one("SELECT conversation, role, text FROM messages WHERE id = ?", (mid,))
    assert len(row["conversation"]) == 200
    assert len(row["role"]) == 20
    assert len(row["text"]) == 20000


def test_more_user_content_columns_are_capped(tmp_path):
    db = Database(str(tmp_path / "caps2.db"))
    db.init()
    db.add_ban("U1", reason="r" * 9000, created_by="c" * 9000)
    row = db._one("SELECT reason, created_by FROM bans WHERE user_id = 'U1'")
    assert len(row["reason"]) == 2000
    assert len(row["created_by"]) == 100

    db.set_game("U1", "g" * 500, "s" * 50000)
    row = db._one("SELECT game, state FROM games WHERE user_id = 'U1'")
    assert len(row["game"]) == 50
    assert len(row["state"]) == 20000

    db.add_mcp_server("n" * 500, "u" * 9000, created_by="c" * 9000)
    row = db._one("SELECT name, url, created_by FROM mcp_servers WHERE name = ?", ("n" * 100,))
    assert len(row["name"]) == 100
    assert len(row["url"]) == 2000
    assert len(row["created_by"]) == 100

    token = db.create_pending_action(
        token="t", user_id="U1", channel_id="C1", thread_ts=None,
        tool_name="n" * 500, args="a" * 20000, summary="s" * 5000, expires_at="x",
    )
    row = db._one("SELECT tool_name, args, summary FROM pending_actions WHERE id = ?", (token,))
    assert len(row["tool_name"]) == 100
    assert len(row["args"]) == 8000
    assert len(row["summary"]) == 500


def test_kv_cache_is_coherent_across_writes(tmp_path):
    db = make_db(tmp_path)
    assert db.kv_get("config:x") is None  # caches the miss
    db.kv_set("config:x", "1")
    assert db.kv_get("config:x") == "1"  # served from cache, not the db
    db.kv_set("config:x", "2")
    assert db.kv_get("config:x") == "2"
    db.kv_del("config:x")
    assert db.kv_get("config:x") is None
    db.kv_set("config:secret_token", "s3cr3t-value")
    assert db.kv_get("config:secret_token") == "s3cr3t-value"
    # a fresh read from disk agrees (cache did not corrupt the stored value)
    db2 = Database(tmp_path / "test.db")
    db2.init()
    assert db2.kv_get("config:secret_token") == "s3cr3t-value"
    assert db2.kv_get("config:x") is None


def test_prune_dm_chats_keeps_newest_in_one_statement(tmp_path):
    db = make_db(tmp_path)
    for i in range(8):
        db.add_dm_chat("U1", f"T{i}", f"chat {i}")
        # distinct timestamps so "newest" is deterministic
        db._execute(
            "UPDATE dm_chats SET last_used_at = ? WHERE user_id = 'U1' AND thread_ts = ?",
            (f"2026-12-13T10:{i:02d}:00", f"T{i}"),
        )
    removed = db.prune_dm_chats("U1", keep=3)
    assert removed == 5
    remaining = {row["thread_ts"] for row in db.dm_chats("U1")}
    assert remaining == {"T5", "T6", "T7"}
