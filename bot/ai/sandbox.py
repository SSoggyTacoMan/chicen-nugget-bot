"""Persistent workspaces for repo investigation and shell work.

A sandbox is just a directory under `DATA_DIR/sandboxes`. `clone_repo` still
exists for one-shot peeks, but a sandbox stays on disk until it is deleted, so
the agent can clone once, read files across turns, run commands, and clean up
later.

The sandbox is a workspace boundary, not a security boundary: commands run as
the same OS user as the bot. Treat it as a place to keep work, not a jail.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot.utils.proc import communicate_capped, make_child_limits

MAX_NAME_LENGTH = 48
MAX_READ_BYTES = 512_000
MAX_WRITE_BYTES = 2_000_000
MAX_UPLOAD_BYTES = 20_000_000
MAX_LIST_ENTRIES = 200
MAX_SEARCH_MATCHES = 60
MAX_SEARCH_LINE_CHARS = 500
# Bounds for a model-supplied regex search: a long pattern or a huge tree can
# make the walk take minutes, and the pattern itself can backtrack for a very
# long time on adversarial lines.
MAX_SEARCH_PATTERN_CHARS = 200
MAX_SEARCH_FILES = 2000
# Background jobs per sandbox; more would let one workspace fork-bomb the host.
MAX_RUNNING_JOBS_PER_SANDBOX = 3
MAX_COMMAND_CHARS = 8_000
# A command like `yes` can print gigabytes in seconds; keep only a slice so a
# sandbox job cannot exhaust the bot's memory.
MAX_EXEC_OUTPUT_BYTES = 256_000
JOB_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_JOB_LOG_BYTES = 2_000_000

# Noise that makes repo search useless. `.git` is always skipped.
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
    "coverage",
    ".turbo",
}


class SandboxError(Exception):
    """A sandbox action the caller can fix."""


def _nested_quantifier(pattern: str) -> bool:
    """True for patterns like ``(a+)+`` that backtrack exponentially.

    The line-length cap bounds ordinary matching, but a quantified group that
    itself contains a quantifier grows exponentially with line length, so those
    patterns are rejected before compiling. Escapes are skipped approximately:
    a quantifier-looking character behind a backslash does not count.
    """
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch != ")":
            i += 1
            continue
        j = i + 1
        if j < n and pattern[j] in "+*?":
            j += 1
        elif j < n and pattern[j] == "{":
            close = pattern.find("}", j)
            if close == -1 or not re.fullmatch(r"\{\d*(?:,\d*)?\}", pattern[j : close + 1]):
                i += 1
                continue
            j = close + 1
        else:
            i += 1
            continue
        # walk back to the '(' that matches this ')'
        depth = 0
        k = i
        while k >= 0:
            c = pattern[k]
            if c == "\\" and k > 0:
                k -= 2
                continue
            if c == ")":
                depth += 1
            elif c == "(":
                depth -= 1
                if depth == 0:
                    body = pattern[k + 1 : i]
                    if re.search(r"(?<!\\)[+*?]|(?<!\\)\{\d", body):
                        return True
                    break
            k -= 1
        i = j
    return False


def safe_name(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise SandboxError("sandbox name is required (letters, numbers, dot, dash, underscore)")
    if "/" in raw or "\\" in raw or raw in {".", ".."}:
        raise SandboxError("sandbox name cannot contain path separators")
    name = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip(".-")
    if not name:
        raise SandboxError("sandbox name is required (letters, numbers, dot, dash, underscore)")
    if len(name) > MAX_NAME_LENGTH:
        raise SandboxError(f"sandbox name is too long (max {MAX_NAME_LENGTH})")
    return name


def safe_env() -> dict[str, str]:
    """Environment for child processes, minus anything that looks secret."""
    blocked = (
        "TOKEN",
        "KEY",
        "SECRET",
        "PASS",
        "AUTH",
        "SSH_",
        "COOKIE",
        "CREDENTIAL",
        "DATABASE_URL",
    )
    return {
        k: v
        for k, v in os.environ.items()
        if not any(marker in k.upper() for marker in blocked)
    }


@dataclass(frozen=True)
class SandboxInfo:
    name: str
    path: Path
    repo: str | None
    created: float
    updated: float


@dataclass(frozen=True)
class ExecResult:
    code: int
    stdout: str
    stderr: str
    timed_out: bool
    cwd: str
    truncated: bool = False


class SandboxManager:
    def __init__(
        self,
        root: Path,
        *,
        max_workspaces: int = 20,
        exec_timeout: int = 120,
        max_exec_timeout: int = 600,
        min_free_bytes: int = 1 * 1024**3,
    ) -> None:
        self.root = Path(root).expanduser()
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.meta_root = self.root / ".meta"
        self.max_workspaces = max(1, max_workspaces)
        self.exec_timeout = max(5, exec_timeout)
        self.max_exec_timeout = max(self.exec_timeout, max_exec_timeout)

    # ------------------------------------------------------------------ paths
    def _ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.meta_root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
            self.meta_root.chmod(0o700)
        except OSError:
            pass

    def _path(self, name: str) -> tuple[str, Path]:
        name = safe_name(name)
        self._ensure()
        path = self.root / name
        resolved = path.resolve()
        root_resolved = self.root.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise SandboxError("sandbox path escapes the sandbox root")
        return name, path

    def _meta_path(self, name: str) -> Path:
        path = (self.meta_root / f"{safe_name(name)}.json").resolve()
        meta_resolved = self.meta_root.resolve()
        if meta_resolved not in path.parents:
            raise SandboxError("sandbox metadata path escapes the meta directory")
        return path

    def _read_meta(self, name: str) -> dict[str, Any]:
        try:
            data = json.loads(self._meta_path(name).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_meta(self, name: str, data: dict[str, Any]) -> None:
        self._ensure()
        self._meta_path(name).write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _touch(self, name: str, **updates: Any) -> None:
        data = self._read_meta(name)
        data.update(updates)
        data["updated"] = time.time()
        self._write_meta(name, data)

    # ------------------------------------------------------------- lifecycle
    def list(self) -> list[SandboxInfo]:
        self._ensure()
        infos: list[SandboxInfo] = []
        for entry in self.root.iterdir():
            if entry.name in {".meta", ".jobs"} or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved = entry.resolve()
                if resolved != self.root.resolve() and self.root.resolve() not in resolved.parents:
                    continue
            except OSError:
                continue
            meta = self._read_meta(entry.name)
            try:
                stat = entry.stat()
            except OSError:
                continue
            infos.append(
                SandboxInfo(
                    name=entry.name,
                    path=entry,
                    repo=meta.get("repo") if isinstance(meta.get("repo"), str) else None,
                    created=float(meta.get("created") or stat.st_ctime),
                    updated=float(meta.get("updated") or stat.st_mtime),
                )
            )
        infos.sort(key=lambda info: info.updated, reverse=True)
        return infos

    def create(self, name: str, *, repo: str | None = None) -> SandboxInfo:
        name, path = self._path(name)
        if path.exists():
            raise SandboxError(f"sandbox {name!r} already exists")
        if len(self.list()) >= self.max_workspaces:
            raise SandboxError(
                f"too many sandboxes (max {self.max_workspaces}); delete one first"
            )
        path.mkdir(parents=True, exist_ok=False)
        now = time.time()
        self._write_meta(name, {"repo": repo, "created": now, "updated": now})
        resolved = path.resolve()
        return SandboxInfo(name=name, path=resolved, repo=repo, created=now, updated=now)

    def delete(self, name: str) -> str:
        name, path = self._path(name)
        if not path.exists():
            raise SandboxError(f"sandbox {name!r} does not exist")
        if path.is_symlink():
            raise SandboxError("refusing to delete a symlinked sandbox")
        if name in self._running_job_sandboxes():
            raise SandboxError(
                f"sandbox {name!r} still has a running background job; wait for it to finish"
            )
        shutil.rmtree(path)
        self._delete_jobs(name)
        try:
            self._meta_path(name).unlink()
        except OSError:
            pass
        return name

    def get(self, name: str) -> SandboxInfo:
        name, path = self._path(name)
        if not path.exists() or not path.is_dir():
            raise SandboxError(f"sandbox {name!r} does not exist")
        meta = self._read_meta(name)
        stat = path.stat()
        return SandboxInfo(
            name=name,
            path=path.resolve(),
            repo=meta.get("repo") if isinstance(meta.get("repo"), str) else None,
            created=float(meta.get("created") or stat.st_ctime),
            updated=float(meta.get("updated") or stat.st_mtime),
        )

    # --------------------------------------------------------------- commands
    async def exec(
        self,
        name: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> ExecResult:
        info = self.get(name)
        command = (command or "").strip()
        if not command:
            raise SandboxError("command is required")
        if len(command) > MAX_COMMAND_CHARS:
            raise SandboxError(f"command is too long (max {MAX_COMMAND_CHARS} chars)")

        workdir = info.path
        if cwd:
            workdir = self._resolve_in(info.path, cwd)
            if not workdir.is_dir():
                raise SandboxError(f"cwd is not a directory: {cwd}")

        timeout_s = max(5, min(int(timeout or self.exec_timeout), self.max_exec_timeout))
        env = safe_env()
        env.update(
            {
                "HOME": str(info.path),
                "TMPDIR": str(info.path / ".tmp"),
                "PYTHONPATH": "",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
                "BASH_ENV": "/dev/null",
                "ENV": "/dev/null",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "TERM": "dumb",
                "CI": "1",
            }
        )
        if extra_env:
            env.update(
                {
                    str(key): str(value)
                    for key, value in extra_env.items()
                    if key not in {"HOME", "TMPDIR"}
                }
            )
        (info.path / ".tmp").mkdir(exist_ok=True)

        shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
        shell_args = [shell]
        if os.path.basename(shell) == "bash":
            # A login shell would source .bash_profile/.profile from the
            # sandbox, which is repo-controlled. The push path passes
            # GITHUB_TOKEN to this process; never execute repo startup files.
            shell_args.extend(["--noprofile", "--norc"])
        shell_args.extend(["-c", command])
        proc = await asyncio.create_subprocess_exec(
            *shell_args,
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=make_child_limits(cpu_seconds=timeout_s + 10),
        )
        captured = await communicate_capped(
            proc,
            timeout=timeout_s,
            max_bytes=MAX_EXEC_OUTPUT_BYTES,
            kill_group=True,
        )

        self._touch(name)
        return ExecResult(
            code=proc.returncode if proc.returncode is not None else -1,
            stdout=captured.stdout.decode(errors="replace").strip(),
            stderr=captured.stderr.decode(errors="replace").strip(),
            timed_out=captured.timed_out,
            cwd=str(workdir.relative_to(info.path)) if workdir != info.path else ".",
            truncated=captured.truncated,
        )

    # ------------------------------------------------------------ background
    def _jobs_root(self) -> Path:
        path = self.root / ".jobs"
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(0o700)
        except OSError:
            pass
        return path

    def _job_meta_path(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{8,32}", job_id or ""):
            raise SandboxError("invalid job id")
        return self._jobs_root() / f"{job_id}.json"

    def _job_files(self, job_id: str) -> list[Path]:
        jobs = self._jobs_root()
        return [
            jobs / f"{job_id}.json",
            jobs / f"{job_id}.log",
            jobs / f"{job_id}.exit",
            jobs / f"{job_id}.sh",
        ]

    def _cleanup_jobs(self) -> None:
        jobs = self._jobs_root()
        cutoff = time.time() - JOB_TTL_SECONDS
        for path in jobs.glob("*.json"):
            meta: dict[str, Any] = {}
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
                started = float(meta.get("started") or 0)
            except (OSError, ValueError):
                started = 0
            if started >= cutoff:
                continue
            pid = int(meta.get("pid") or 0)
            if pid > 0:
                try:
                    os.kill(pid, 0)
                    continue
                except ProcessLookupError:
                    pass
                except PermissionError:
                    continue
            for item in self._job_files(path.stem):
                try:
                    item.unlink()
                except OSError:
                    pass

    def _trim_job_log(self, log: Path) -> None:
        try:
            if log.stat().st_size <= MAX_JOB_LOG_BYTES:
                return
            with log.open("rb+") as handle:
                handle.seek(-MAX_JOB_LOG_BYTES, 2)
                tail = handle.read()
                handle.seek(0)
                handle.truncate()
                handle.write(tail)
        except OSError:
            pass

    def _delete_jobs(self, sandbox: str) -> None:
        jobs = self._jobs_root()
        for path in jobs.glob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("sandbox") != sandbox:
                continue
            for item in self._job_files(path.stem):
                try:
                    item.unlink()
                except OSError:
                    pass

    async def start_job(
        self,
        name: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        info = self.get(name)
        command = (command or "").strip()
        if not command:
            raise SandboxError("command is required")
        if len(command) > MAX_COMMAND_CHARS:
            raise SandboxError(f"command is too long (max {MAX_COMMAND_CHARS} chars)")
        workdir = info.path
        if cwd:
            workdir = self._resolve_in(info.path, cwd)
            if not workdir.is_dir():
                raise SandboxError(f"cwd is not a directory: {cwd}")
        timeout_s = max(5, min(int(timeout or self.exec_timeout), self.max_exec_timeout))

        self._cleanup_jobs()
        running = self._running_jobs_for(name)
        if running >= MAX_RUNNING_JOBS_PER_SANDBOX:
            raise SandboxError(
                f"sandbox {name!r} already has {running} background jobs running "
                f"(max {MAX_RUNNING_JOBS_PER_SANDBOX}); wait for one to finish"
            )
        jobs = self._jobs_root()
        job_id = uuid.uuid4().hex[:12]
        script = jobs / f"{job_id}.sh"
        log = jobs / f"{job_id}.log"
        exit_file = jobs / f"{job_id}.exit"
        timeout_bin = shutil.which("timeout")
        # macOS has no coreutils `timeout`. Fall back to a watchdog inside the
        # job so a hung background command cannot run (and log) forever.
        watchdog = ""
        if not timeout_bin:
            watchdog = (
                f"( sleep {timeout_s}; kill -9 0 2>/dev/null ) &\n"
                "watchdog=$!\n"
            )
        script.write_text(
            "#!/usr/bin/env bash\n"
            f"cd {shlex.quote(str(workdir))} || exit 1\n"
            f"{watchdog}"
            f"{command}\n"
            "code=$?\n"
            + ("kill -9 \"$watchdog\" 2>/dev/null\n" if watchdog else "")
            + f"printf '%s' \"$code\" > {shlex.quote(str(exit_file))}\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        env = safe_env()
        env.update(
            {
                "HOME": str(info.path),
                "TMPDIR": str(info.path / ".tmp"),
                "PYTHONPATH": "",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
                "BASH_ENV": "/dev/null",
                "ENV": "/dev/null",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "TERM": "dumb",
                "CI": "1",
            }
        )
        (info.path / ".tmp").mkdir(exist_ok=True)
        runner = f"bash {shlex.quote(str(script))}"
        if timeout_bin:
            runner = f"{shlex.quote(timeout_bin)} {timeout_s}s {runner}"
        wrapper = (
            f"nohup {runner} > {shlex.quote(str(log))} 2>&1 & echo $!"
        )
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            wrapper,
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            # inherited by the nohup'd job; no CPU cap, the job's own
            # `timeout` wrapper bounds its wall time
            preexec_fn=make_child_limits(cpu_seconds=None),
        )
        started = await communicate_capped(proc, timeout=10, max_bytes=64_000)
        if started.timed_out:
            raise SandboxError("could not start the background job") from None
        stdout_b, stderr_b = started.stdout, started.stderr
        pid_text = stdout_b.decode(errors="replace").strip().splitlines()
        try:
            pid = int(pid_text[-1]) if pid_text else 0
        except ValueError:
            pid = 0
        if proc.returncode != 0 or not pid:
            detail = stderr_b.decode(errors="replace").strip()[:300]
            raise SandboxError(f"could not start the background job: {detail or 'unknown error'}")
        meta = {
            "job_id": job_id,
            "sandbox": name,
            "command": command[:500],
            "cwd": str(workdir.relative_to(info.path)) if workdir != info.path else ".",
            "pid": pid,
            "started": time.time(),
            "timeout": timeout_s,
        }
        self._job_meta_path(job_id).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._touch(name)
        return meta

    def job_status(self, job_id: str) -> dict[str, Any]:
        meta_path = self._job_meta_path(job_id)
        if not meta_path.is_file():
            raise SandboxError(f"job {job_id!r} does not exist")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SandboxError(f"could not read job {job_id!r}") from exc
        exit_file = self._jobs_root() / f"{job_id}.exit"
        log = self._jobs_root() / f"{job_id}.log"
        exit_code: int | None = None
        if exit_file.is_file():
            try:
                exit_code = int(exit_file.read_text(encoding="utf-8").strip() or "-1")
            except ValueError:
                exit_code = -1
        pid = int(meta.get("pid") or 0)
        running = False
        if exit_code is None and pid > 0:
            try:
                os.kill(pid, 0)
                running = True
            except ProcessLookupError:
                running = False
            except PermissionError:
                running = True
        tail = ""
        if log.is_file():
            self._trim_job_log(log)
            with log.open("rb") as handle:
                handle.seek(max(0, log.stat().st_size - 4000))
                tail = handle.read().decode("utf-8", errors="replace").strip()
        return {
            "job_id": job_id,
            "sandbox": meta.get("sandbox"),
            "command": meta.get("command"),
            "status": "running" if running else ("done" if exit_code is not None else "stopped"),
            "exit_code": exit_code,
            "output": tail,
        }

    def list_jobs(self, name: str | None = None) -> list[dict[str, Any]]:
        self._cleanup_jobs()
        jobs: list[dict[str, Any]] = []
        for path in self._jobs_root().glob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            if name and meta.get("sandbox") != name:
                continue
            job_id = meta.get("job_id") or path.stem
            exit_file = self._jobs_root() / f"{job_id}.exit"
            pid = int(meta.get("pid") or 0)
            if exit_file.is_file():
                status = "done"
            elif pid > 0:
                try:
                    os.kill(pid, 0)
                    status = "running"
                except ProcessLookupError:
                    status = "orphaned"
                except PermissionError:
                    status = "running"
            else:
                status = "stopped"
            jobs.append(
                {
                    "job_id": job_id,
                    "sandbox": meta.get("sandbox"),
                    "command": (meta.get("command") or "")[:200],
                    "started": meta.get("started"),
                    "status": status,
                }
            )
        jobs.sort(key=lambda item: float(item.get("started") or 0), reverse=True)
        return jobs[:20]

    def _running_jobs_for(self, name: str) -> int:
        """Live background jobs of one sandbox (meta json without an .exit file)."""
        count = 0
        jobs = self._jobs_root()
        for path in jobs.glob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("sandbox") != name:
                continue
            if (jobs / f"{path.stem}.exit").is_file():
                continue
            pid = int(meta.get("pid") or 0)
            if pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            count += 1
        return count

    def _running_job_sandboxes(self) -> set[str]:
        """Every sandbox with a live job, not just the newest 20 jobs.

        ``list_jobs`` truncates its display output. Using it for the safety
        check would let an old running job fall off the list and get its
        sandbox deleted by retention.
        """
        running: set[str] = set()
        jobs = self._jobs_root()
        for path in jobs.glob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            sandbox = meta.get("sandbox")
            if not isinstance(sandbox, str) or not sandbox:
                continue
            if (jobs / f"{path.stem}.exit").is_file():
                continue
            pid = int(meta.get("pid") or 0)
            if pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            running.add(sandbox)
        return running

    def prune_stale(self, days: int) -> list[str]:
        if days <= 0:
            return []
        cutoff = time.time() - days * 86400
        running = self._running_job_sandboxes()
        removed: list[str] = []
        for info in self.list():
            if info.name in running or info.updated >= cutoff:
                continue
            try:
                self.delete(info.name)
                removed.append(info.name)
            except SandboxError:
                continue
        return removed

    # ----------------------------------------------------------------- files
    def _resolve_in(self, root: Path, rel_path: str) -> Path:
        rel = (rel_path or "").strip().lstrip("/")
        target = (root / rel).resolve() if rel else root.resolve()
        root_resolved = root.resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise SandboxError("access denied: path escapes the sandbox")
        return target

    def read(
        self,
        name: str,
        path: str,
        *,
        offset: int = 1,
        limit: int = 150,
    ) -> str:
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if not target.is_file():
            raise SandboxError(f"file not found: {path}")
        if target.stat().st_size > MAX_READ_BYTES:
            raise SandboxError(f"file is too large to read (max {MAX_READ_BYTES} bytes)")
        offset = max(1, int(offset))
        limit = max(1, min(500, int(limit)))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        selected = lines[offset - 1 : offset - 1 + limit]
        self._touch(name)
        return "\n".join(
            f"{i}: {line}" for i, line in enumerate(selected, start=offset)
        ) or "(empty file)"

    def write(
        self,
        name: str,
        path: str,
        content: str,
        *,
        append: bool = False,
    ) -> str:
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if target == info.path or target.is_dir():
            raise SandboxError("path must point at a file")
        data = content or ""
        size = len(data.encode("utf-8"))
        if size > MAX_WRITE_BYTES:
            raise SandboxError(f"content is too large (max {MAX_WRITE_BYTES} bytes)")
        self._ensure_disk_room()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a" if append else "w", encoding="utf-8") as handle:
            handle.write(data)
        self._touch(name)
        action = "appended" if append else "wrote"
        return f"{action} {size} bytes to {target.relative_to(info.path)}"

    def write_bytes(
        self,
        name: str,
        path: str,
        data: bytes,
        *,
        max_bytes: int = MAX_WRITE_BYTES,
    ) -> str:
        """Write raw bytes (an email attachment, a downloaded file) into a workspace."""
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if target == info.path or target.is_dir():
            raise SandboxError("path must point at a file")
        if len(data) > max_bytes:
            raise SandboxError(f"file is too large (max {max_bytes} bytes)")
        self._ensure_disk_room()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self._touch(name)
        return f"wrote {len(data)} bytes to {target.relative_to(info.path)}"

    def edit(
        self,
        name: str,
        path: str,
        find: str,
        replace: str,
        *,
        count: int = 0,
    ) -> str:
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if not target.is_file():
            raise SandboxError(f"file not found: {path}")
        if target.stat().st_size > MAX_READ_BYTES:
            raise SandboxError(f"file is too large to edit (max {MAX_READ_BYTES} bytes)")
        if not find:
            raise SandboxError("find text is required")
        text = target.read_text(encoding="utf-8", errors="replace")
        total = text.count(find)
        if total == 0:
            return f"no match for {find!r} in {path}"
        limit = count if count > 0 else -1
        updated = text.replace(find, replace or "", limit)
        replaced = min(count, total) if count > 0 else total
        # Re-validate right before writing so a path swapped for a symlink
        # since the first check cannot redirect the write outside the sandbox.
        target = self._resolve_in(info.path, path)
        if not target.is_file():
            raise SandboxError(f"file not found: {path}")
        target.write_text(updated, encoding="utf-8")
        self._touch(name)
        return f"replaced {replaced} occurrence(s) in {path}"

    def file_bytes(
        self,
        name: str,
        path: str,
        *,
        max_bytes: int = MAX_UPLOAD_BYTES,
    ) -> tuple[str, bytes]:
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if not target.is_file():
            raise SandboxError(f"file not found: {path}")
        size = target.stat().st_size
        if size > max_bytes:
            raise SandboxError(f"file is too large to upload (max {max_bytes} bytes)")
        self._touch(name)
        return target.name, target.read_bytes()

    def list_files(self, name: str, path: str = "") -> str:
        info = self.get(name)
        target = self._resolve_in(info.path, path)
        if not target.exists():
            raise SandboxError(f"path not found: {path}")
        if target.is_file():
            rel = target.relative_to(info.path)
            return f"file: {rel} ({target.stat().st_size} bytes)"
        entries: list[str] = []
        for item in sorted(target.iterdir()):
            if item.name in SKIP_DIRS and item.is_dir():
                continue
            if item.is_symlink():
                continue
            rel = item.relative_to(info.path)
            suffix = "/" if item.is_dir() else ""
            entries.append(f"{rel}{suffix}")
        self._touch(name)
        return "\n".join(entries[:MAX_LIST_ENTRIES]) or "(empty directory)"

    def search(self, name: str, pattern: str) -> str:
        info = self.get(name)
        pattern = (pattern or "").strip()
        if not pattern:
            raise SandboxError("pattern is required for search")
        if len(pattern) > MAX_SEARCH_PATTERN_CHARS:
            raise SandboxError(f"pattern is too long (max {MAX_SEARCH_PATTERN_CHARS} chars)")
        if _nested_quantifier(pattern):
            raise SandboxError(
                "pattern has a nested quantifier (like (a+)+) and could backtrack "
                "for a very long time; simplify it"
            )
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(pattern), re.IGNORECASE)

        matches: list[str] = []
        scanned = 0
        for dirpath, dirnames, filenames in os.walk(info.path):
            dirnames[:] = [
                d for d in dirnames if d not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d))
            ]
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                if full.is_symlink():
                    continue
                scanned += 1
                if scanned > MAX_SEARCH_FILES:
                    break
                try:
                    if full.stat().st_size > MAX_READ_BYTES:
                        continue
                    lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                rel = full.relative_to(info.path)
                for index, line in enumerate(lines, start=1):
                    # skip very long lines: bounds regex backtracking work per line
                    if len(line) > MAX_SEARCH_LINE_CHARS:
                        continue
                    if rx.search(line):
                        matches.append(f"{rel}:{index}: {line.strip()}")
                        if len(matches) >= MAX_SEARCH_MATCHES:
                            break
                if len(matches) >= MAX_SEARCH_MATCHES:
                    break
            if len(matches) >= MAX_SEARCH_MATCHES or scanned > MAX_SEARCH_FILES:
                break

        self._touch(name)
        if not matches:
            return f"no matches for pattern: {pattern}"
        return "\n".join(matches)

    def disk_free(self) -> int:
        self._ensure()
        return shutil.disk_usage(self.root).free

    def _ensure_disk_room(self) -> None:
        """Refuse writes when the disk is nearly full (statfs is cheap)."""
        if self.min_free_bytes and self.disk_free() < self.min_free_bytes:
            raise SandboxError(
                "the disk is almost full; free some space before writing into the sandbox"
            )
