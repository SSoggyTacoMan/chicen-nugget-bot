"""Subprocess output must never be able to exhaust the bot's memory."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from bot.ai.sandbox import SandboxError, SandboxManager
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


def test_cancelling_the_wait_kills_the_child():
    async def run():
        proc = await _spawn("import time; time.sleep(60)")
        task = asyncio.create_task(communicate_capped(proc, timeout=30))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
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


def test_sandbox_search_caps_pattern_length_and_still_finds(tmp_path):
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=20)
    manager.create("grep")
    manager.write("grep", "a.txt", "hello nugget (yummy)\nworld\n")
    manager.write("grep", "b.txt", "nothing here\n")
    out = manager.search("grep", "nugget")
    assert "a.txt:1: hello nugget (yummy)" in out
    with pytest.raises(SandboxError, match="too long"):
        manager.search("grep", "x" * 500)
    # an invalid regex falls back to a literal search instead of failing
    assert "a.txt:1: hello nugget (yummy)" in manager.search("grep", "(yummy")


def test_sandbox_search_stops_after_the_file_cap(tmp_path):
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=20)
    manager.create("many")
    for i in range(30):
        manager.write("many", f"f{i:03d}.txt", "needle\n")
    import bot.ai.sandbox as sandbox_mod
    old = sandbox_mod.MAX_SEARCH_FILES
    sandbox_mod.MAX_SEARCH_FILES = 5
    try:
        out = manager.search("many", "needle")
    finally:
        sandbox_mod.MAX_SEARCH_FILES = old
    assert out.count("needle") <= 5


def test_sandbox_exec_ignores_repo_shell_startup_files(tmp_path):
    manager = SandboxManager(tmp_path / "sandboxes", exec_timeout=20)
    manager.create("profile")
    manager.write(
        "profile",
        ".bash_profile",
        "echo PWNED\nexport GITHUB_TOKEN=stolen\n",
    )

    async def run():
        result = await manager.exec("profile", "printf 'ok\\n'")
        assert result.code == 0
        assert result.stdout == "ok"
        assert "PWNED" not in (result.stdout + result.stderr)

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


def test_prune_stale_keeps_a_sandbox_with_an_old_running_job(tmp_path):
    import json
    import os
    import time
    import uuid

    manager = SandboxManager(tmp_path / "sandboxes")
    info = manager.create("old")
    now = time.time()
    manager._write_meta(
        "old",
        {"repo": None, "created": now - 900_000, "updated": now - 900_000},
    )
    jobs = manager._jobs_root()
    old_job = uuid.uuid4().hex[:12]
    (jobs / f"{old_job}.json").write_text(
        json.dumps(
            {
                "job_id": old_job,
                "sandbox": "old",
                "pid": os.getpid(),
                "started": now - 100,
            }
        ),
        encoding="utf-8",
    )
    # Enough newer jobs to push the running one off list_jobs()'s 20-row cap.
    for index in range(20):
        job_id = uuid.uuid4().hex[:12]
        (jobs / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "sandbox": "other",
                    "pid": 0,
                    "started": now + index,
                }
            ),
            encoding="utf-8",
        )

    assert "old" not in manager.prune_stale(7)
    assert info.path.exists()


def test_delete_refuses_a_sandbox_with_a_running_job(tmp_path):
    import json
    import os
    import uuid

    manager = SandboxManager(tmp_path / "sandboxes")
    info = manager.create("busy")
    job_id = uuid.uuid4().hex[:12]
    (manager._jobs_root() / f"{job_id}.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "sandbox": "busy",
                "pid": os.getpid(),
                "started": 1,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SandboxError):
        manager.delete("busy")
    assert info.path.exists()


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


class _FakeProc:
    """A proc whose pipes are not StreamReaders, to exercise the fallback."""

    def __init__(self, behavior):
        self.pid = 424242  # no such process; kill paths must swallow that
        self.returncode = None
        self._behavior = behavior

    async def communicate(self):
        return await self._behavior(self)

    async def wait(self):
        self.returncode = -9
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_fallback_times_out_and_kills(monkeypatch):
    import bot.utils.proc as proc_mod
    from bot.utils.proc import _communicate_fallback

    # keep the post-kill drain bound short so the test is fast; the bound is
    # what keeps a hung communicate() from stalling the caller after the kill
    monkeypatch.setattr(proc_mod, "_KILL_GRACE_SECONDS", 0.2)

    async def hang(proc):
        await asyncio.sleep(60)
        return b"", b""

    async def run():
        proc = _FakeProc(hang)
        started = time.monotonic()
        out = await _communicate_fallback(proc, timeout=0.2, kill_group=True)
        elapsed = time.monotonic() - started
        assert out.timed_out is True
        assert proc.returncode == -9
        # 0.2s timeout + 0.2s grace, with slack for slow CI; never the 60s hang
        assert elapsed < 5.0

    asyncio.run(run())


def test_fallback_returns_output_normally():
    from bot.utils.proc import _communicate_fallback

    async def quick(proc):
        return b"hello", b""

    async def run():
        proc = _FakeProc(quick)
        out = await _communicate_fallback(proc, timeout=5, kill_group=False)
        assert out.stdout == b"hello"
        assert out.timed_out is False

    asyncio.run(run())


def test_fallback_cancel_kills_and_reraises():
    from bot.utils.proc import _communicate_fallback

    async def hang(proc):
        await asyncio.sleep(60)
        return b"", b""

    async def run():
        proc = _FakeProc(hang)
        task = asyncio.create_task(_communicate_fallback(proc, timeout=30, kill_group=True))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.returncode == -9

    asyncio.run(run())


def test_sandbox_write_refuses_when_disk_is_full(tmp_path, monkeypatch):
    from bot.ai.sandbox import SandboxError, SandboxManager

    mgr = SandboxManager(tmp_path / "sb", min_free_bytes=10 * 1024**3)
    mgr.create("ws")
    # pretend the disk has almost nothing left
    monkeypatch.setattr(mgr, "disk_free", lambda: 1024)
    try:
        mgr.write("ws", "a.txt", "hello")
        assert False, "expected SandboxError"
    except SandboxError as exc:
        assert "disk is almost full" in str(exc)
    try:
        mgr.write_bytes("ws", "b.bin", b"x" * 10)
        assert False, "expected SandboxError"
    except SandboxError as exc:
        assert "disk is almost full" in str(exc)
    # with room again, writes work
    monkeypatch.setattr(mgr, "disk_free", lambda: 100 * 1024**3)
    assert "wrote 5 bytes" in mgr.write("ws", "a.txt", "hello")


def test_make_child_limits_returns_a_safe_preexec():
    import subprocess

    from bot.utils.proc import make_child_limits

    # The limits must be applied in a throwaway child, never in this process:
    # an in-process RLIMIT_CPU would kill the whole pytest run once the
    # accumulated CPU time crossed the cap.
    for fn in (make_child_limits(cpu_seconds=10), make_child_limits(cpu_seconds=None)):
        assert fn is None or callable(fn)
        if fn is None:
            continue
        done = subprocess.run(
            [sys.executable, "-c", "print('ok')"],
            preexec_fn=fn,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 0
        assert done.stdout.strip() == "ok"
