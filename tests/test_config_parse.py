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


def test_channel_id_lists_are_normalized_to_uppercase(monkeypatch):
    from bot.config import load_settings

    monkeypatch.setenv("AI_CHANNELS", "c123,g456,*")
    monkeypatch.setenv("AI_AMBIENT_CHANNELS", "c789")
    monkeypatch.setenv("AI_THREAD_SUMMARY_CHANNELS", "cabc")
    monkeypatch.setenv("WATCHED_CHANNEL_IDS", "cdef")
    monkeypatch.setenv("AUTO_JOIN_CHANNELS", "c111")
    s = load_settings()
    assert s.ai_channels == frozenset({"C123", "G456", "*"})
    assert s.ai_ambient_channels == frozenset({"C789"})
    assert s.ai_thread_summary_channels == frozenset({"CABC"})
    assert s.watched_channel_ids == frozenset({"CDEF"})
    assert s.auto_join_channels == frozenset({"C111"})
    # lookups are case-insensitive too
    assert s.ai_allowed("c123") is True
    assert s.thread_summary_allowed("cabc") is True


def test_user_ids_are_normalized_to_uppercase(monkeypatch):
    from bot.config import load_settings

    monkeypatch.setenv("OWNER_USER_ID", "uowner1")
    monkeypatch.setenv("ADMIN_USER_IDS", "uadmin1,UADMIN2")
    monkeypatch.setenv("MODERATOR_USER_IDS", "umod1")
    s = load_settings()
    assert s.owner_user_id == "UOWNER1"
    assert s.is_admin("uadmin1") is True
    assert s.is_admin("UADMIN2") is True
    assert s.is_admin("UADMIN1") is True  # owner is always admin
    assert s.is_moderator("UMOD1") is True
    assert s.is_admin("URANDOM") is False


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
