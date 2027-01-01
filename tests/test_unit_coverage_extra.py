from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from bot.utils.dice import RollResult, roll
from bot.utils.timeparse import (
    describe_recurrence,
    format_when,
    next_occurrence,
    parse_when,
)


UTC = ZoneInfo("UTC")
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("recurrence", "expected"),
    [
        (None, "once"),
        ("every:1", "every 1m"),
        ("every:60", "every 1h"),
        ("every:1440", "every 1d"),
        ("every:bad", "every:bad"),
        ("daily:08:30", "daily at 08:30"),
        ("weekdays:09:00", "weekdays at 09:00"),
        ("weekly:0:18:00", "weekly on mon at 18:00"),
        ("weekly:99:18:00", "weekly:99:18:00"),
    ],
)
def test_describe_recurrence(recurrence, expected):
    assert describe_recurrence(recurrence) == expected


def test_format_when_converts_to_requested_timezone():
    when = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    assert format_when(when, ZoneInfo("America/New_York")) == (
        "Mon 09 Nov 2026, 07:00 EST"
    )


@pytest.mark.parametrize(
    "text",
    [
        "today 11:00 already past",
        "tomorrow 25:00 bad hour",
        "tomorrow 12:60 bad minute",
        "2026-02-30 09:00 bad date",
        "13pm bad hour",
        "every 0m bad duration",
    ],
)
def test_parse_when_rejects_invalid_inputs(text):
    assert parse_when(text, now=NOW, tz=UTC) is None


def test_parse_when_naive_now_uses_supplied_timezone():
    parsed = parse_when(
        "in 15m call", now=datetime(2026, 11, 9, 12, 0), tz=UTC
    )
    assert parsed is not None
    assert parsed.when == datetime(2026, 11, 9, 12, 15, tzinfo=timezone.utc)
    assert parsed.rest == "call"


@pytest.mark.parametrize(
    "recurrence",
    ["daily:nope", "daily:25:00", "weekly:bad", "unknown:10"],
)
def test_next_occurrence_rejects_malformed_recurrences(recurrence):
    assert next_occurrence(recurrence, NOW, UTC) is None


def test_next_occurrence_naive_after_uses_supplied_timezone():
    zone = ZoneInfo("America/New_York")
    result = next_occurrence("daily:08:30", datetime(2026, 11, 9, 12, 0), zone)
    assert result == datetime(2026, 11, 10, 8, 30, tzinfo=zone)


@pytest.mark.parametrize(
    "notation",
    ["51d6", "1d1001", "1d6+10001", "1d6-10001"],
)
def test_roll_rejects_out_of_range_values(notation):
    assert roll(notation) is None


@pytest.mark.parametrize(
    ("modifier", "expected"),
    [(0, "[2, 5]"), (3, "[2, 5] + 3"), (-3, "[2, 5] - 3")],
)
def test_roll_breakdown_formats_modifier(modifier, expected):
    result = RollResult(
        notation="2d6",
        rolls=[2, 5],
        modifier=modifier,
        total=7 + modifier,
        sides=6,
    )
    assert result.breakdown == expected
