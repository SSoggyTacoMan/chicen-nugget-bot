from types import SimpleNamespace
from zoneinfo import ZoneInfo

from bot.utils import tz as tz_module


def test_tzinfo_uses_the_configured_zone(monkeypatch):
    monkeypatch.setattr(
        tz_module, "settings", SimpleNamespace(timezone="America/New_York")
    )
    assert tz_module.tzinfo() == ZoneInfo("America/New_York")
    assert tz_module.tz_name() == "America/New_York"


def test_tzinfo_falls_back_to_utc_for_an_invalid_zone(monkeypatch):
    monkeypatch.setattr(tz_module, "settings", SimpleNamespace(timezone="Mars/Olympus"))
    assert tz_module.tzinfo() == ZoneInfo("UTC")
    assert tz_module.tz_name() == "Mars/Olympus"
