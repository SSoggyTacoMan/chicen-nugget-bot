from bot.features.access import admin_channel_id
from bot.features.scheduler import _shift_hhmm
from bot.features.threads import has_usergroup_mention, wants_thread_anchor
from bot.runtime import runtime


def test_has_usergroup_mention():
    assert has_usergroup_mention("hey <!subteam^S0123456789> look here")
    assert has_usergroup_mention("<!subteam^S0123456789|designers>")
    assert not has_usergroup_mention("hey <@U0123456789>")
    assert not has_usergroup_mention("@designers")
    assert not has_usergroup_mention("")


def test_wants_thread_anchor():
    assert wants_thread_anchor("<!subteam^S0123456789> :thread:")
    assert wants_thread_anchor("<!subteam^S0123456789> 🧵")
    assert not wants_thread_anchor("<!subteam^S0123456789> hello")
    assert not wants_thread_anchor("")


def test_moderator_cannot_approve_their_own_access_request(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from bot.db import Database
    from bot.features import access

    db = Database(str(tmp_path / "access.db"))
    db.init()
    request_id = db.create_access_request("U1", "let me in")
    settings = SimpleNamespace(
        owner_user_id="U_OWNER",
        can_moderate=lambda user: user in {"U1", "U_ADMIN"},
        access_channel_id="C_PRIVATE",
    )
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        client = AsyncMock()
        body = {
            "user": {"id": "U1"},
            "channel": {"id": "D1"},
            "message": {"ts": "9.9"},
            "actions": [{"value": str(request_id)}],
        }
        with patch("bot.features.access.invite_to_channel", AsyncMock()) as invite:
            asyncio.run(access.on_approve(AsyncMock(), body, client))
        invite.assert_not_called()
        assert db.access_request(request_id)["status"] == "pending"
        assert "own access request" in client.chat_postEphemeral.await_args.kwargs["text"]
    finally:
        runtime.db, runtime.settings = old
        db.close()


def test_reminder_cap_is_per_user(tmp_path):
    from types import SimpleNamespace

    from bot.db import Database
    from bot.reminders import create_reminder
    from bot.utils.timeparse import parse_when
    from bot.utils.tz import tzinfo

    db = Database(str(tmp_path / "reminders.db"))
    db.init()
    settings = SimpleNamespace(
        max_reminders=200, max_reminders_per_user=2, owner_user_id="U_OWNER"
    )
    parsed = parse_when("in 1h test", tz=tzinfo())
    assert parsed is not None

    def make(user: str):
        return create_reminder(
            db,
            settings,
            user_id=user,
            target=f"dm:{user}",
            parsed=parsed,
            text="test",
            tz=tzinfo(),
        )

    assert make("U1") is not None
    assert make("U1") is not None
    assert make("U1") is None
    assert make("U2") is not None
    # The owner is not blocked by the per-person cap.
    assert make("U_OWNER") is not None
    db.close()


def test_shift_hhmm():
    assert _shift_hhmm("20:00", -10) == "19:50"
    assert _shift_hhmm("00:05", -10) == "23:55"
    assert _shift_hhmm("09:30", 45) == "10:15"
    assert _shift_hhmm("23:30", 60) == "00:30"
    assert _shift_hhmm("nonsense", -10) == "00:00"


def test_admin_channel_id_resolution(tmp_path):
    from unittest.mock import MagicMock

    from bot.db import Database

    db = Database(str(tmp_path / "test_access.db"))
    db.init()
    mock_settings = MagicMock()
    mock_settings.admin_channel_id = "C_DEFAULT_ADMIN"

    old_db = runtime.db
    old_settings = runtime.settings
    try:
        runtime.db = db
        runtime.settings = mock_settings

        # Default fallback
        assert admin_channel_id() == "C_DEFAULT_ADMIN"

        # Explicit channel in db
        db.kv_set("config:admin_channel_id", "C_CUSTOM_ADMIN")
        assert admin_channel_id() == "C_CUSTOM_ADMIN"

        # 'dm' or 'dms' routes to None (meaning admin DMs)
        db.kv_set("config:admin_channel_id", "dm")
        assert admin_channel_id() is None

        db.kv_set("config:admin_channel_id", "dms")
        assert admin_channel_id() is None
    finally:
        runtime.db = old_db
        runtime.settings = old_settings


def test_recap_channel_id_and_channel_override(tmp_path):
    from unittest.mock import MagicMock

    from bot.db import Database
    from bot.features.recaps import recap_channel_id

    db = Database(str(tmp_path / "test_recap.db"))
    db.init()
    mock_settings = MagicMock()
    mock_settings.recap_channel_id = "C_PUBLIC_DEFAULT"

    old_db = runtime.db
    old_settings = runtime.settings
    try:
        runtime.db = db
        runtime.settings = mock_settings

        # Default fallback
        assert recap_channel_id() == "C_PUBLIC_DEFAULT"

        # Global recaps disabled
        db.kv_set("config:recaps", "false")
        assert recap_channel_id() is None
        db.kv_del("config:recaps")

        # Custom channel in db
        db.kv_set("config:recap_channel_id", "C_CUSTOM_RECAP")
        assert recap_channel_id() == "C_CUSTOM_RECAP"

        # Disabled via config:recap_channel_id = none
        db.kv_set("config:recap_channel_id", "none")
        assert recap_channel_id() is None

        # Reset back to custom channel
        db.kv_set("config:recap_channel_id", "C_CUSTOM_RECAP")
        # Per-channel disable
        db.kv_set("config:recaps:C_CUSTOM_RECAP", "false")
        assert recap_channel_id() is None

        # Re-enable per-channel
        db.kv_set("config:recaps:C_CUSTOM_RECAP", "true")
        assert recap_channel_id() == "C_CUSTOM_RECAP"
    finally:
        runtime.db = old_db
        runtime.settings = old_settings



def test_poll_blocks_have_unique_action_ids():
    from bot.features.polls import _blocks

    poll = {
        "id": "abc123",
        "question": "pick one",
        "options": ["a", "b", "c", "d", "e"],
        "closed": False,
    }
    blocks = _blocks(poll, [0, 0, 0, 0, 0], 0)
    action_blocks = [block for block in blocks if block.get("type") == "actions"]
    assert action_blocks
    for block in action_blocks:
        ids = [element["action_id"] for element in block["elements"]]
        assert len(ids) == len(set(ids)), ids


def test_prune_now_clamps_absurd_retention_days(tmp_path):
    from types import SimpleNamespace

    from bot.db import Database
    from bot.features import retention

    db = Database(str(tmp_path / "ret.db"))
    db.init()
    db.kv_set("config:memory_retention_days", "999999999")
    db.kv_set("config:sandbox_ttl_days", "999999999")
    settings = SimpleNamespace(
        memory_retention_days=30,
        sandbox_ttl_days=7,
        sandbox_dir=str(tmp_path / "sb"),
        sandbox_max_workspaces=5,
        sandbox_exec_timeout=30,
        sandbox_max_exec_timeout=120,
        data_dir=tmp_path,
    )
    # must not raise OverflowError
    result = retention.prune_now(db, settings)
    assert result["messages"] == 0
