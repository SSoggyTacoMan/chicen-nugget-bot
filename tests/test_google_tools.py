import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from bot.ai.tools import (
    ToolContext,
    Toolbox,
    _docs_text,
    _google_api_error,
    _task_due,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def _context(*, is_owner=True, is_admin=True, approval_token=""):
    settings = SimpleNamespace(
        google_access_token="token",
        google_refresh_token=None,
        google_client_id=None,
        google_client_secret=None,
        google_redirect_uri="http://localhost:9876/oauth2callback",
        admin_private_access=False,
    )
    return ToolContext(
        db=MagicMock(),
        settings=settings,
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U_OWNER",
        channel_id="D1",
        thread_ts=None,
        is_dm=True,
        is_owner=is_owner,
        is_admin=is_admin,
        approval_token=approval_token,
    )


def _box(ctx):
    return Toolbox(ctx.settings, ctx.db)


def test_docs_text_flattens_paragraphs_and_tables():
    body = [
        {"paragraph": {"elements": [{"textRun": {"content": "hello "}}]}},
        {"paragraph": {"elements": [{"textRun": {"content": "world\n"}}]}},
        {
            "table": {
                "tableRows": [
                    {
                        "tableCells": [
                            {"content": [{"paragraph": {"elements": [{"textRun": {"content": "a"}}]}}]},
                            {"content": [{"paragraph": {"elements": [{"textRun": {"content": "b"}}]}}]},
                        ]
                    }
                ]
            }
        },
    ]
    assert _docs_text(body) == "hello world\na | b\n"


def test_task_due_accepts_a_bare_date():
    assert _task_due("2026-12-07") == "2026-12-07T00:00:00.000Z"
    assert _task_due("2026-12-07T10:30:00Z") == "2026-12-07T10:30:00Z"
    assert _task_due("") == ""


def test_google_api_error_points_at_the_setup_fix():
    missing_scope = FakeResponse(
        403, {"error": {"message": "Request had insufficient authentication scopes."}}
    )
    assert "setup google link" in _google_api_error("Google Docs", missing_scope)

    disabled = FakeResponse(
        403,
        {
            "error": {
                "message": "Google Docs API has not been used in project 1 before or it is disabled."
            }
        },
    )
    assert "turned off" in _google_api_error("Google Docs", disabled)

    rejected = FakeResponse(401, {"error": {"message": "Invalid Credentials"}})
    assert "rejected the Google token" in _google_api_error("Google Docs", rejected)


def test_google_docs_create_writes_content():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    calls = []

    async def fake_post(self, url, *args, **kwargs):
        calls.append((url, kwargs.get("json")))
        if url.endswith("/v1/documents"):
            return FakeResponse(200, {"documentId": "doc-123"})
        return FakeResponse(200, {})

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        result = asyncio.run(
            box.execute(
                "google_docs",
                {"action": "create", "title": "Notes", "content": "hello"},
                ctx,
            )
        )

    assert "created Google Doc 'Notes'" in result
    assert "doc-123" in result
    assert calls[1][0].endswith("/documents/doc-123:batchUpdate")
    inserted = calls[1][1]["requests"][0]["insertText"]
    assert inserted["text"] == "hello"
    assert inserted["location"]["index"] == 1


def test_google_docs_append_uses_the_document_end():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    calls = []

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(200, {"body": {"content": [{"endIndex": 42}]}})

    async def fake_post(self, url, *args, **kwargs):
        calls.append((url, kwargs.get("json")))
        return FakeResponse(200, {})

    with patch.object(httpx.AsyncClient, "get", new=fake_get), patch.object(
        httpx.AsyncClient, "post", new=fake_post
    ):
        result = asyncio.run(
            box.execute(
                "google_docs",
                {"action": "append", "document_id": "doc-123", "content": "more"},
                ctx,
            )
        )

    assert "appended" in result
    inserted = calls[0][1]["requests"][0]["insertText"]
    assert inserted["location"]["index"] == 41


def test_google_sheets_append_posts_rows():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    calls = []

    async def fake_post(self, url, *args, **kwargs):
        calls.append((url, kwargs.get("json"), kwargs.get("params")))
        return FakeResponse(200, {"updates": {"updatedRange": "Sheet1!A2:C2"}})

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        result = asyncio.run(
            box.execute(
                "google_sheets",
                {
                    "action": "append",
                    "spreadsheet_id": "sheet-123",
                    "range": "Sheet1!A1",
                    "values": [["2026-12-05", "lunch", "12"]],
                },
                ctx,
            )
        )

    assert "appended 1 row(s)" in result
    assert calls[0][0].endswith(":append")
    assert calls[0][1]["values"] == [["2026-12-05", "lunch", "12"]]
    assert calls[0][2]["valueInputOption"] == "USER_ENTERED"


def test_google_sheets_rejects_empty_values():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    result = asyncio.run(
        box.execute(
            "google_sheets",
            {"action": "append", "spreadsheet_id": "sheet-123", "values": []},
            ctx,
        )
    )
    assert "values is required" in result


def test_google_tasks_add_normalizes_due():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    calls = []

    async def fake_post(self, url, *args, **kwargs):
        calls.append((url, kwargs.get("json")))
        return FakeResponse(
            200,
            {"id": "task-1", "title": "ship it", "due": "2026-12-07T00:00:00.000Z"},
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        result = asyncio.run(
            box.execute(
                "google_tasks",
                {"action": "add", "title": "ship it", "due": "2026-12-07"},
                ctx,
            )
        )

    assert "added Google Task 'ship it'" in result
    assert calls[0][0].endswith("/users/@me/lists/@default/tasks")
    assert calls[0][1]["due"] == "2026-12-07T00:00:00.000Z"


def test_google_drive_upload_from_text():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    posts = []
    puts = []

    async def fake_post(self, url, *args, **kwargs):
        posts.append((url, kwargs.get("json"), kwargs.get("params")))
        return FakeResponse(
            200, {}, headers={"location": "https://upload.example/session-1"}
        )

    async def fake_put(self, url, *args, **kwargs):
        puts.append((url, kwargs.get("content"), kwargs.get("headers")))
        return FakeResponse(
            200, {"id": "file-1", "name": "notes.md", "webViewLink": "https://drive/file-1"}
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "put", new=fake_put
    ):
        result = asyncio.run(
            box.execute(
                "google_drive",
                {"action": "upload", "name": "notes.md", "content": "# hi"},
                ctx,
            )
        )

    assert "uploaded 'notes.md' to Drive" in result
    assert posts[0][0].endswith("/upload/drive/v3/files")
    assert posts[0][2]["uploadType"] == "resumable"
    assert posts[0][1]["mimeType"] == "text/markdown"
    assert puts[0][0] == "https://upload.example/session-1"
    assert puts[0][1] == b"# hi"
    assert puts[0][2]["Content-Type"] == "text/markdown"


def test_google_drive_share_makes_the_file_public():
    ctx = _context(approval_token="approved")
    box = _box(ctx)

    async def fake_post(self, url, *args, **kwargs):
        assert url.endswith("/permissions")
        return FakeResponse(200, {"id": "perm-1"})

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(200, {"name": "Doc", "webViewLink": "https://drive/doc"})

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "get", new=fake_get
    ):
        result = asyncio.run(
            box.execute(
                "google_drive", {"action": "share", "file_id": "file-1"}, ctx
            )
        )

    assert "anyone with the link" in result
    assert "https://drive/doc" in result


def test_google_tools_are_owner_only_and_deferred():
    owner_ctx = _context()
    box = _box(owner_ctx)
    names = box.all_tool_names()
    assert {"google_docs", "google_sheets", "google_tasks"} <= names
    assert {"google_docs", "google_sheets", "google_tasks"} <= Toolbox.DEFERRED_TOOLS
    assert not ({"google_docs", "google_sheets", "google_tasks"} & Toolbox.GUEST_TOOLS)

    guest = _context(is_owner=False, is_admin=False)
    result = asyncio.run(box.execute("google_docs", {"action": "read"}, guest))
    assert "only the owner/admin" in result


def test_new_google_tools_require_approval_for_writes():
    from bot.features import approvals

    assert approvals.approval_reason("google_docs", {"action": "read"}) is None
    assert approvals.approval_reason("google_docs", {"action": "create"}) == "create a Google Doc"
    assert approvals.approval_reason("google_sheets", {"action": "update"}) == "update a Google Sheet"
    assert approvals.approval_reason("google_tasks", {"action": "add"}) == "add a Google Task"
    assert approvals.approval_reason("google_drive", {"action": "upload"}) == "upload a Drive file"
    assert approvals.approval_reason("google_drive", {"action": "search"}) is None
