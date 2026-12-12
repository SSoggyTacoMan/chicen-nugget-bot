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


def test_every_config_env_var_is_documented_in_env_example():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    config_src = (root / "bot" / "config.py").read_text(encoding="utf-8")
    used = set(re.findall(r'_(?:str|int|float|bool|list|path|quiet_hours)\("([A-Z][A-Z_0-9]+)"', config_src))
    documented = set(
        re.findall(
            r"^#?\s*([A-Z][A-Z_0-9]+)=",
            (root / ".env.example").read_text(encoding="utf-8"),
            re.M,
        )
    )
    missing = used - documented
    assert missing == set(), f"env vars missing from .env.example: {sorted(missing)}"
