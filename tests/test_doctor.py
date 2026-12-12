import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bot.features import doctor
from bot.runtime import runtime


def _settings(**overrides):
    values = {
        "is_admin": lambda user: user == "U_ADMIN",
        "ai_enabled": False,
        "browser_enabled": False,
        "data_dir": MagicMock(),
        "sandbox_dir": MagicMock(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_doctor_is_admin_only(monkeypatch):
    old = runtime.settings
    runtime.settings = _settings()
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(doctor, "post_ephemeral", ephemeral)
        asyncio.run(
            doctor.cmd_doctor(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U1"},
                SimpleNamespace(),
            )
        )
        assert "admin only" in ephemeral.await_args.args[3]
    finally:
        runtime.settings = old


def test_doctor_reports_healthy_and_missing_pieces(tmp_path, monkeypatch):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"oauth_config": {"scopes": {"bot": ["chat:write"]}}}),
        encoding="utf-8",
    )
    settings = _settings()
    settings.sandbox_dir = tmp_path / "sandbox"
    settings.sandbox_dir.mkdir()
    old = (
        runtime.db,
        runtime.settings,
        runtime.client,
        runtime.user_client,
        runtime.agent,
        runtime.user_gateway,
    )
    runtime.db = MagicMock()
    runtime.db.integrity_check.return_value = "ok"
    runtime.settings = settings
    runtime.client = SimpleNamespace()
    runtime.user_client = None
    runtime.agent = None
    runtime.user_gateway = None
    try:
        monkeypatch.setattr(doctor, "MANIFEST_PATH", manifest)
        monkeypatch.setattr(
            doctor, "granted_scopes", AsyncMock(return_value={"chat:write"})
        )
        ephemeral = AsyncMock()
        monkeypatch.setattr(doctor, "post_ephemeral", ephemeral)
        monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda _name: None)
        monkeypatch.setattr(
            "bot.features.retention.storage_report",
            lambda *_args: "*storage*\n• data: 1.0MB",
        )
        monkeypatch.setattr(
            doctor.integrations,
            "github_config",
            lambda *_args: {"token": "", "repo": ""},
        )
        monkeypatch.setattr(
            doctor,
            "runtime",
            runtime,
        )
        monkeypatch.setattr(
            "bot.features.watchers.watcher_config",
            lambda: {
                "github_ci": False,
                "github_notifications": False,
                "email": False,
                "urls": (),
            },
        )

        asyncio.run(
            doctor.cmd_doctor(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U_ADMIN"},
                SimpleNamespace(),
            )
        )
        text = ephemeral.await_args.args[3]
        assert "*nugget doctor*" in text
        assert "sqlite: ok" in text
        assert "bot scopes match the manifest" in text
        assert "boi: not configured" in text
        assert "ai: disabled" in text
        assert "voice: off" in text
        assert "memory: embeddings off" in text
        assert "browser: playwright is not installed" in text
        assert "sandbox: host path" in text
        assert "storage: • data: 1.0MB" in text
        assert "github: no token, reads only" in text
        assert "gateway: off" in text
        assert "watchers: off" in text
    finally:
        (
            runtime.db,
            runtime.settings,
            runtime.client,
            runtime.user_client,
            runtime.agent,
            runtime.user_gateway,
        ) = old


def test_doctor_keeps_going_when_checks_fail(tmp_path, monkeypatch):
    settings = _settings()
    settings.sandbox_dir = tmp_path / "missing-sandbox"
    old = (
        runtime.db,
        runtime.settings,
        runtime.client,
        runtime.user_client,
        runtime.agent,
        runtime.user_gateway,
    )
    runtime.db = MagicMock()
    runtime.db.integrity_check.side_effect = RuntimeError("db broken")
    runtime.settings = settings
    runtime.client = SimpleNamespace()
    runtime.user_client = SimpleNamespace(
        auth_test=AsyncMock(side_effect=RuntimeError("bad user token"))
    )
    runtime.agent = None
    runtime.user_gateway = None
    try:
        monkeypatch.setattr(doctor, "MANIFEST_PATH", tmp_path / "missing.json")
        ephemeral = AsyncMock()
        monkeypatch.setattr(doctor, "post_ephemeral", ephemeral)
        monkeypatch.setattr(
            "bot.features.retention.storage_report",
            lambda *_args: (_ for _ in ()).throw(RuntimeError("no storage")),
        )
        monkeypatch.setattr(
            doctor.integrations,
            "github_config",
            lambda *_args: {"token": "", "repo": "org/repo"},
        )
        monkeypatch.setattr(
            "bot.features.watchers.watcher_config",
            lambda: (_ for _ in ()).throw(RuntimeError("no watchers")),
        )

        asyncio.run(
            doctor.cmd_doctor(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U_ADMIN"},
                SimpleNamespace(),
            )
        )
        text = ephemeral.await_args.args[3]
        assert "sqlite: db broken" in text
        assert "bot scopes:" in text
        assert "boi: bad user token" in text
        assert "storage: no storage" in text
        assert "watchers: off" in text
    finally:
        (
            runtime.db,
            runtime.settings,
            runtime.client,
            runtime.user_client,
            runtime.agent,
            runtime.user_gateway,
        ) = old


def test_doctor_backticked_values_are_injection_safe():
    import inspect

    from bot.features import doctor

    src = inspect.getsource(doctor)
    # every `...` span in the report must go through inline_code, so a model
    # name or display name from a provider API can't close the code span
    import re

    spans = re.findall(r"`([^`\n]+)`", src)
    raw = [s for s in spans if "{" in s and "inline_code" not in s]
    assert raw == [], raw
