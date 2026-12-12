"""Env parsing helpers must never crash or produce non-finite numbers."""

from bot.config import _float, _int


def test_int_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("TEST_INT_X", "12")
    assert _int("TEST_INT_X", 5) == 12
    monkeypatch.setenv("TEST_INT_X", "abc")
    assert _int("TEST_INT_X", 5) == 5
    monkeypatch.setenv("TEST_INT_X", "1e3")
    assert _int("TEST_INT_X", 5) == 5


def test_float_rejects_nan_and_inf(monkeypatch):
    monkeypatch.setenv("TEST_FLOAT_X", "1.5")
    assert _float("TEST_FLOAT_X", 0.5) == 1.5
    for bad in ("nan", "inf", "-inf", "1e999", "oops"):
        monkeypatch.setenv("TEST_FLOAT_X", bad)
        assert _float("TEST_FLOAT_X", 0.5) == 0.5, bad
