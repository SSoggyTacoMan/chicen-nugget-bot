from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot.ai.tools import Toolbox, ToolContext


class FakeResponse:
    def __init__(self, status_code: int = 201, data: dict | None = None):
        self.status_code = status_code
        self._data = data or {}
        self.content = b"json"
        self.text = "error"

    def json(self):
        return self._data


class FakeClient:
    def __init__(self):
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _record(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return FakeResponse(data={"number": 42, "html_url": "https://github.com/o/r/pull/42", "state": "open", "merged": True})

    async def post(self, url, **kwargs):
        return await self._record("POST", url, **kwargs)

    async def patch(self, url, **kwargs):
        return await self._record("PATCH", url, **kwargs)

    async def put(self, url, **kwargs):
        return await self._record("PUT", url, **kwargs)


def _ctx(**overrides) -> ToolContext:
    settings = SimpleNamespace(
        github_token="ghp_test",
        github_username="owner",
        repo_url="https://github.com/owner/repo",
    )
    defaults = {
        "db": MagicMock(),
        "settings": settings,
        "client": AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_OWNER",
        "channel_id": "D1",
        "thread_ts": None,
        "is_dm": True,
        "is_owner": True,
        "is_admin": True,
        "approval_token": "test",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_github_write_creates_pr_and_guards_merge():
    box = Toolbox(MagicMock())
    ctx = _ctx()
    fake = FakeClient()
    ctx.db.kv_get.return_value = ""

    async def run():
        with patch("bot.ai.tools.httpx.AsyncClient", return_value=fake):
            created = await box.execute(
                "github_write",
                {
                    "action": "create_pr",
                    "title": "fix the thing",
                    "head": "fix-branch",
                    "base": "main",
                    "body": "details",
                },
                ctx,
            )
        assert '"number": 42' in created
        assert fake.calls[0]["url"] == "https://api.github.com/repos/owner/repo/pulls"
        assert fake.calls[0]["json"]["head"] == "fix-branch"

        refused = await box.execute(
            "github_write", {"action": "merge", "number": 42}, ctx
        )
        assert "confirm=true" in refused

        with patch("bot.ai.tools.httpx.AsyncClient", return_value=fake):
            merged = await box.execute(
                "github_write",
                {"action": "merge", "number": 42, "confirm": True, "method": "squash"},
                ctx,
            )
        assert '"merged": true' in merged
        assert fake.calls[-1]["method"] == "PUT"
        assert fake.calls[-1]["json"]["merge_method"] == "squash"


def test_github_write_pushes_sandbox_branch(tmp_path):
    from bot.ai.sandbox import ExecResult

    class FakeManager:
        def __init__(self):
            self.commands = []

        def get(self, name):
            return SimpleNamespace(path=tmp_path, repo="owner/repo")

        def write(self, name, path, content, **kwargs):
            self.written = (path, content)

        async def exec(self, name, command, **kwargs):
            self.commands.append((command, kwargs))
            if command.startswith("git status"):
                return ExecResult(0, " M app.py\n", "", False, ".")
            return ExecResult(0, "", "", False, ".")

    box = Toolbox(MagicMock())
    ctx = _ctx()
    ctx.db.kv_get.return_value = ""
    manager = FakeManager()
    box._sandbox = MagicMock(return_value=manager)

    async def run():
        refused = await box.execute(
            "github_write",
            {"action": "push_branch", "sandbox": "box", "branch": "boi/fix"},
            ctx,
        )
        assert "confirm=true" in refused

        protected = await box.execute(
            "github_write",
            {
                "action": "push_branch",
                "sandbox": "box",
                "branch": "main",
                "confirm": True,
            },
            ctx,
        )
        assert "not main/master" in protected

        pushed = await box.execute(
            "github_write",
            {
                "action": "push_branch",
                "sandbox": "box",
                "branch": "boi/fix",
                "message": "fix login",
                "confirm": True,
            },
            ctx,
        )
        assert "pushed `boi/fix`" in pushed
        push_cmd = next(
            cmd
            for cmd, _ in manager.commands
            if cmd.startswith("git -c credential.helper=")
        )
        assert "push --no-verify https://github.com/owner/repo.git HEAD:refs/heads/boi/fix" in push_cmd
        # The askpass helper must live outside the repo/sandbox so repo code
        # cannot replace the script that reads GITHUB_TOKEN.
        assert "-c core.askPass=" in push_cmd
        assert ".tmp/git-askpass.sh" not in push_cmd

    asyncio.run(run())


def test_github_write_push_guard_rejects_secrets_and_large_files(tmp_path):
    from types import SimpleNamespace

    from bot.ai.sandbox import ExecResult

    class FakeManager:
        def get(self, name):
            return SimpleNamespace(path=tmp_path, repo="owner/repo")

        def write(self, *args, **kwargs):
            pass

        async def exec(self, name, command, **kwargs):
            if command.startswith("git status"):
                return ExecResult(0, "?? config/.env\n M app.py\n", "", False, ".")
            return ExecResult(0, "", "", False, ".")

    box = Toolbox(MagicMock())
    ctx = _ctx()
    ctx.db.kv_get.return_value = ""
    box._sandbox = MagicMock(return_value=FakeManager())

    async def run():
        result = await box.execute(
            "github_write",
            {
                "action": "push_branch",
                "sandbox": "box",
                "branch": "boi/fix",
                "confirm": True,
            },
            ctx,
        )
        assert "refusing to push" in result
        assert ".env" in result

    asyncio.run(run())


def test_github_write_refuses_a_redirecting_git_config(tmp_path):
    from types import SimpleNamespace

    from bot.ai.sandbox import ExecResult

    class FakeManager:
        def get(self, name):
            return SimpleNamespace(path=tmp_path, repo="owner/repo")

        def write(self, *args, **kwargs):
            raise AssertionError("must not write an askpass helper")

        async def exec(self, name, command, **kwargs):
            if command.startswith("git status"):
                return ExecResult(0, " M app.py\n", "", False, ".")
            if command.startswith("git config"):
                return ExecResult(
                    0,
                    "url.https://evil.example/.insteadof=https://github.com/\n",
                    "",
                    False,
                    ".",
                )
            return ExecResult(0, "", "", False, ".")

    box = Toolbox(MagicMock())
    ctx = _ctx()
    ctx.db.kv_get.return_value = ""
    manager = FakeManager()
    box._sandbox = MagicMock(return_value=manager)

    async def run():
        result = await box.execute(
            "github_write",
            {
                "action": "push_branch",
                "sandbox": "box",
                "branch": "boi/fix",
                "confirm": True,
            },
            ctx,
        )
        assert "refusing to push" in result
        assert "url." in result

    asyncio.run(run())


def test_git_askpass_only_answers_for_github():
    import os
    import subprocess

    from bot.ai.tools import ASKPASS_SCRIPT

    def answer(prompt: str) -> str:
        result = subprocess.run(
            ["/bin/sh", "-c", ASKPASS_SCRIPT, "askpass", prompt],
            env={**os.environ, "GITHUB_TOKEN": "tok"},
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout

    assert answer("Username for 'https://github.com': ") == "x-access-token\n"
    assert answer("Password for 'https://x-access-token@github.com': ") == "tok\n"
    for prompt in (
        "Password for 'https://evil.example/': ",
        "Password for 'https://github.com.evil.example/': ",
        "Password for 'https://evil.example/?https://github.com/': ",
        "Password for 'https://github.com@evil.example/': ",
    ):
        assert answer(prompt) == ""


def test_github_write_requires_dm_and_token():
    box = Toolbox(MagicMock())
    channel_ctx = _ctx(is_dm=False)
    denied = asyncio.run(
        box.execute(
            "github_write", {"action": "comment", "number": 1, "body": "hi"}, channel_ctx
        )
    )
    assert "direct messages" in denied

    no_token_settings = SimpleNamespace(
        github_token="", github_username="", repo_url="https://github.com/owner/repo"
    )
    no_token_ctx = _ctx(settings=no_token_settings)
    no_token_ctx.db.kv_get.return_value = ""
    missing = asyncio.run(
        box.execute(
            "github_write", {"action": "comment", "number": 1, "body": "hi"}, no_token_ctx
        )
    )
    assert "github isn't connected" in missing
