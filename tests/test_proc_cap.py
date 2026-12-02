"""Subprocess output must never be able to exhaust the bot's memory."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from bot.ai.sandbox import SandboxManager
from bot.utils.proc import communicate_capped


def _spawn(code: str) -> asyncio.subprocess.Process:
    return asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )


def test_noisy_child_is_capped_but_still_finishes():
    async def run():
        proc = await _spawn("import sys; sys.stdout.write('x' * 8_000_000)")
        captured = await communicate_capped(proc, timeout=20, max_bytes=4096)
        assert len(captured.stdout) == 4096
        assert captured.truncated is True
        assert captured.timed_out is False

    asyncio.run(run())


def test_timeout_kills_the_child_and_keeps_partial_output():
    async def run():
        proc = await _spawn(
            "import sys, time; sys.stdout.write('before\\n'); sys.stdout.flush(); "
            "time.sleep(60)"
        )
        captured = await communicate_capped(proc, timeout=0.5, max_bytes=4096)
        assert captured.timed_out is True
        assert b"before" in captured.stdout
        # The process group was killed, not left running in the background.
        assert proc.returncode is not None

    asyncio.run(run())


def test_sandbox_exec_caps_a_runaway_command(tmp_path):
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=20)
    manager.create("noisy")

    async def run():
        result = await manager.exec(
            "noisy",
            "yes trunca | head -c 5000000",
            timeout=20,
        )
        assert result.truncated is True
        assert len(result.stdout) <= 300_000

    asyncio.run(run())


def test_sandbox_exec_still_reports_normal_output(tmp_path):
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=20)
    manager.create("normal")

    async def run():
        result = await manager.exec("normal", "printf 'hello\\n'")
        assert result.code == 0
        assert result.stdout == "hello"
        assert result.truncated is False
        assert result.timed_out is False

    asyncio.run(run())


def test_sandbox_job_has_a_timeout_without_coreutils(tmp_path, monkeypatch):
    """macOS has no `timeout`; the job script must still stop itself."""
    markers: list[str] = []
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=5)

    monkeypatch.setattr("bot.ai.sandbox.shutil.which", lambda name: None)
    original = Path.write_text

    def capture(self, text, *args, **kwargs):
        markers.append(text)
        return original(self, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", capture)
    info = manager.create("jobs")

    async def run():
        await manager.start_job("jobs", "printf 'done\\n'")

    asyncio.run(run())
    scripts = [text for text in markers if text.startswith("#!/usr/bin/env bash")]
    assert len(scripts) == 1
    assert "kill -9 0" in scripts[0]
    assert info.path.exists()
