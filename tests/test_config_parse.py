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


def test_numeric_limits_are_clamped(monkeypatch):
    from bot.config import load_settings

    monkeypatch.setenv("AI_MAX_TOKENS", "99999999")
    monkeypatch.setenv("AI_HISTORY_LIMIT", "99999999")
    monkeypatch.setenv("THREAD_SUMMARY_MAX_MESSAGES", "-50")
    monkeypatch.setenv("IMAP_PORT", "0")
    s = load_settings()
    assert s.ai_max_tokens == 65536
    assert s.ai_history_limit == 500
    assert s.thread_summary_max_messages == 100
    assert s.imap_port == 1

    monkeypatch.setenv("AI_MAX_TOKENS", "0")
    monkeypatch.setenv("AI_HISTORY_LIMIT", "-3")
    monkeypatch.setenv("IMAP_PORT", "70000")
    s = load_settings()
    assert s.ai_max_tokens == 1
    assert s.ai_history_limit == 1
    assert s.imap_port == 65535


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
