"""Bounded subprocess output capture.

``asyncio.subprocess.Process.communicate()`` keeps every byte a child writes in
memory. A runaway command (``yes``, ``cat /dev/zero``, a noisy build) can then
exhaust the bot's RAM long before its timeout fires, taking the whole process
down. These helpers keep draining the pipes so the child never blocks on a full
buffer, but stop storing once ``max_bytes`` is reached.

They never write to stdin, so they are only for children that do not need input.
"""

from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass

DEFAULT_MAX_BYTES = 256_000
# How long to wait for the pipes to reach EOF after a kill.
_KILL_GRACE_SECONDS = 5.0
_CHUNK = 65_536


@dataclass(frozen=True)
class CappedOutput:
    stdout: bytes
    stderr: bytes
    timed_out: bool
    truncated: bool


async def _drain(stream: asyncio.StreamReader | None, cap: int) -> tuple[bytes, bool]:
    """Read a pipe to EOF, keeping at most ``cap`` bytes."""
    if stream is None:
        return b"", False
    kept = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_CHUNK)
        if not chunk:
            break
        room = cap - len(kept)
        if room > 0:
            kept.extend(chunk[:room])
            if len(chunk) > room:
                truncated = True
        else:
            truncated = True
    return bytes(kept), truncated


def kill_process_tree(proc: asyncio.subprocess.Process, *, group: bool = True) -> None:
    """SIGKILL a child, preferring its whole process group when it owns one."""
    if proc.returncode is not None:
        return
    if group:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


async def _result(task: asyncio.Task[tuple[bytes, bool]]) -> tuple[bytes, bool]:
    if not task.done() or task.cancelled():
        return b"", True
    try:
        return task.result()
    except Exception:  # noqa: BLE001 - a failed read is just a lost stream
        return b"", True


async def _communicate_fallback(
    proc: asyncio.subprocess.Process, *, timeout: float, kill_group: bool
) -> CappedOutput:
    """Old ``communicate()`` behavior for processes without real pipes.

    Production always spawns with ``asyncio.subprocess.PIPE``, but test doubles
    and exotic transports may not expose ``StreamReader`` objects. Falling back
    keeps them working; the cap still applies whenever the pipes are real.
    """
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return CappedOutput(stdout or b"", stderr or b"", False, False)
    except TimeoutError:
        kill_process_tree(proc, group=kill_group)
        try:
            # bounded: a hung communicate() must not hang the caller again
            # after the kill (real processes return at once; test doubles may not)
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_KILL_GRACE_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            stdout, stderr = b"", b""
        return CappedOutput(stdout or b"", stderr or b"", True, False)
    except asyncio.CancelledError:
        kill_process_tree(proc, group=kill_group)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            pass
        raise


async def communicate_capped(
    proc: asyncio.subprocess.Process,
    *,
    timeout: float,
    max_bytes: int = DEFAULT_MAX_BYTES,
    kill_group: bool = True,
) -> CappedOutput:
    """Wait for ``proc`` with a timeout and a per-stream output cap.

    On timeout the child (and its process group when ``kill_group`` is set) is
    killed, then the pipes are drained so the caller can still show what it
    managed to print. The caller is responsible for spawning the process with
    the pipes it wants captured.
    """
    cap = max(1, int(max_bytes))
    streams = (proc.stdout, proc.stderr)
    if not all(
        stream is None or isinstance(stream, asyncio.StreamReader)
        for stream in streams
    ):
        return await _communicate_fallback(proc, timeout=timeout, kill_group=kill_group)

    out_task = asyncio.create_task(_drain(proc.stdout, cap))
    err_task = asyncio.create_task(_drain(proc.stderr, cap))
    pending: set[asyncio.Task[tuple[bytes, bool]]] = set()
    timed_out = False

    try:
        _, pending = await asyncio.wait(
            {out_task, err_task}, timeout=max(0.0, timeout)
        )
        if pending:
            timed_out = True
            kill_process_tree(proc, group=kill_group)
            # Give the pipes a moment to close after the kill. A grandchild that
            # escaped the group can hold them open forever, so never wait unbounded.
            _, pending = await asyncio.wait(pending, timeout=_KILL_GRACE_SECONDS)

        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        stdout, out_truncated = await _result(out_task)
        stderr, err_truncated = await _result(err_task)
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
            except TimeoutError:
                pass
        return CappedOutput(
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            truncated=out_truncated or err_truncated,
        )
    except asyncio.CancelledError:
        # /nugget stop cancels the turn that is awaiting us. The child must not
        # keep running after the user is told it stopped.
        kill_process_tree(proc, group=kill_group)
        for task in (out_task, err_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(out_task, err_task, return_exceptions=True)
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
            except (TimeoutError, asyncio.CancelledError):
                pass
        raise


__all__ = [
    "CappedOutput",
    "DEFAULT_MAX_BYTES",
    "communicate_capped",
    "kill_process_tree",
]
