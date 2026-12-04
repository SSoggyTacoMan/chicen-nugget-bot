from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from bot import reminders
from bot.db import Database
from bot.utils.timeparse import ParsedWhen


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "reminders.db"))
    db.init()
    return db


def _parsed(*, when: datetime | None = None, recurrence: str | None = None) -> ParsedWhen:
    return ParsedWhen(
        when=when or datetime.now(UTC) + timedelta(hours=1),
        recurrence=recurrence,
        rest="",
        matched="",
    )


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "max_reminders": 100,
        "max_reminders_per_user": 25,
        "owner_user_id": "U_OWNER",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_target_labels_cover_dms_and_channels():
    assert reminders.dm_target("U1") == "dm:U1"
    assert reminders.target_label("dm:U1") == "your DMs"
    assert reminders.target_label("C123") == "<#C123>"
    assert reminders.target_label("G123") == "<#G123>"
    assert reminders.target_label("U123") == "U123"


def test_create_reminder_stores_the_next_run(tmp_path):
    db = _db(tmp_path)
    when = datetime.now(UTC) + timedelta(minutes=30)
    created = reminders.create_reminder(
        db,
        _settings(),
        user_id="U1",
        target="dm:U1",
        parsed=_parsed(when=when),
        text="stretch",
        tz=UTC,
    )
    assert created is not None
    row = db.reminder(created["id"])
    assert row["text"] == "stretch"
    assert row["target"] == "dm:U1"
    assert row["recurrence"] is None
    assert row["done"] == 0


def test_create_reminder_enforces_the_global_limit(tmp_path):
    db = _db(tmp_path)
    assert (
        reminders.create_reminder(
            db,
            _settings(max_reminders=0),
            user_id="U1",
            target="dm:U1",
            parsed=_parsed(),
            text="nope",
            tz=UTC,
        )
        is None
    )


def test_create_reminder_enforces_the_per_user_limit_but_spares_the_owner(tmp_path):
    db = _db(tmp_path)
    settings = _settings(max_reminders_per_user=1)
    db.add_reminder(
        user_id="U2",
        target="dm:U2",
        text="first",
        next_run=datetime.now(UTC) + timedelta(hours=1),
        recurrence=None,
    )
    assert (
        reminders.create_reminder(
            db,
            settings,
            user_id="U2",
            target="dm:U2",
            parsed=_parsed(),
            text="second",
            tz=UTC,
        )
        is None
    )
    assert (
        reminders.create_reminder(
            db,
            settings,
            user_id="U_OWNER",
            target="dm:U_OWNER",
            parsed=_parsed(),
            text="owner can still add",
            tz=UTC,
        )
        is not None
    )


def test_recurring_reminder_with_a_past_start_moves_to_the_next_occurrence(tmp_path):
    db = _db(tmp_path)
    past = datetime.now(UTC) - timedelta(hours=2)
    created = reminders.create_reminder(
        db,
        _settings(),
        user_id="U1",
        target="dm:U1",
        parsed=_parsed(when=past, recurrence="every:10"),
        text="water",
        tz=UTC,
    )
    assert created is not None
    assert created["next_run"] > datetime.now(UTC)


def test_confirmation_and_reminder_lines_render_expected_fields():
    next_run = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)
    reminder = {
        "id": 7,
        "next_run": next_run,
        "recurrence": "daily:09:30",
        "text": "stand up\nand stretch",
        "target": "dm:U1",
    }
    confirmation = reminders.confirmation_text(reminder, UTC, "dm:U1", kind="alarm")
    assert "alarm *#7*" in confirmation
    assert "daily at 09:30" in confirmation
    assert "your DMs" in confirmation

    stored = dict(reminder, next_run=next_run.timestamp())
    line = reminders.reminder_line(stored, UTC)
    assert "*#7* stand up and stretch" in line
    assert "daily at 09:30" in line
    assert "\n" not in line.split("\n    next:", 1)[0]

    long_reminder = dict(stored, text="x" * 200)
    assert "..." in reminders.reminder_line(long_reminder, UTC)
