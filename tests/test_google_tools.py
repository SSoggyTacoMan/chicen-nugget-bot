import asyncio
import base64
import email
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from bot.ai.tools import (
    MAX_API_RESPONSE_BYTES,
    ToolContext,
    Toolbox,
    _docs_text,
    _free_slots,
    _get_json_capped,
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
        google_api_key="test-google-key",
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
    assert approvals.approval_reason("google_calendar", {"action": "rsvp"}) == "rsvp a calendar event"
    assert (
        approvals.approval_reason("google_slides", {"action": "create"})
        == "create a Google Slides deck"
    )
    assert approvals.approval_reason("google_slides", {"action": "read"}) is None
    assert approvals.approval_reason("google_sheets", {"action": "update"}) == "update a Google Sheet"
    assert approvals.approval_reason("google_tasks", {"action": "add"}) == "add a Google Task"
    assert approvals.approval_reason("google_drive", {"action": "upload"}) == "upload a Drive file"
    assert approvals.approval_reason("google_drive", {"action": "search"}) is None


def test_free_slots_skips_weekends_and_busy_blocks():
    tz = timezone.utc
    now = datetime(2026, 12, 7, 9, 0, tzinfo=tz)  # Monday
    busy = [
        (
            datetime(2026, 12, 7, 10, 0, tzinfo=tz),
            datetime(2026, 12, 7, 11, 0, tzinfo=tz),
        )
    ]
    slots = _free_slots(
        now,
        days=2,
        duration=30,
        start_hour=9,
        end_hour=18,
        blocks=busy,
        tz=tz,
    )
    assert "2026-12-07T09:00+00:00" in slots
    assert all(slot.startswith("2026-12-07") for slot in slots)
    assert not any(slot.startswith("2026-12-07T10:") for slot in slots)
    saturday = datetime(2026, 12, 5, 9, 0, tzinfo=tz)
    assert (
        _free_slots(
            saturday,
            days=1,
            duration=30,
            start_hour=9,
            end_hour=18,
            blocks=[],
            tz=tz,
        )
        == []
    )


def test_google_calendar_rsvp_updates_self_response():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    patches = []

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(
            200,
            {
                "summary": "Standup",
                "attendees": [
                    {"email": "me@example.com", "self": True, "responseStatus": "needsAction"},
                    {"email": "you@example.com"},
                ],
            },
        )

    async def fake_patch(self, url, *args, **kwargs):
        patches.append(kwargs.get("json"))
        return FakeResponse(200, {})

    with patch.object(httpx.AsyncClient, "get", new=fake_get), patch.object(
        httpx.AsyncClient, "patch", new=fake_patch
    ):
        result = asyncio.run(
            box.execute(
                "google_calendar",
                {"action": "rsvp", "event_id": "e1", "response": "accepted"},
                ctx,
            )
        )

    assert "rsvp'd accepted to 'Standup'" in result
    assert patches[0]["attendees"][0]["responseStatus"] == "accepted"


def test_gmail_reply_threads_and_sets_headers():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    sent = {}

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(
            200,
            {
                "threadId": "th1",
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Hi"},
                        {"name": "From", "value": "Alice <alice@example.com>"},
                        {"name": "Message-ID", "value": "<m1@example.com>"},
                        {"name": "References", "value": "<m0@example.com>"},
                    ]
                },
            },
        )

    async def fake_post(self, url, *args, **kwargs):
        sent["url"] = url
        sent["json"] = kwargs.get("json")
        return FakeResponse(200, {"id": "m2"})

    with patch.object(httpx.AsyncClient, "get", new=fake_get), patch.object(
        httpx.AsyncClient, "post", new=fake_post
    ):
        result = asyncio.run(
            box.execute(
                "gmail",
                {"action": "reply", "message_id": "m1", "body": "hello"},
                ctx,
            )
        )

    assert "replied to 'Re: Hi'" in result
    assert sent["json"]["threadId"] == "th1"
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(sent["json"]["raw"]))
    assert parsed["To"] == "alice@example.com"
    assert parsed["Subject"] == "Re: Hi"
    assert parsed["In-Reply-To"] == "<m1@example.com>"
    assert "<m0@example.com> <m1@example.com>" == parsed["References"]


def test_gmail_attachment_writes_into_sandbox():
    ctx = _context(approval_token="approved")
    box = _box(ctx)

    def payload_for(url):
        if "/attachments/" in url:
            return {"data": base64.urlsafe_b64encode(b"hello").decode("ascii")}
        return {
            "payload": {
                "parts": [
                    {
                        "filename": "a.txt",
                        "mimeType": "text/plain",
                        "body": {"attachmentId": "att1", "size": 5},
                    }
                ]
            }
        }

    def fake_stream(self, method, url, *args, **kwargs):
        body = json.dumps(payload_for(url)).encode()
        return _FakeStreamResp(200, [body], {"content-length": str(len(body))})

    sandbox = MagicMock()
    sandbox.write_bytes.return_value = "wrote 5 bytes to a.txt"
    with patch.object(httpx.AsyncClient, "stream", new=fake_stream), patch.object(
        Toolbox, "_sandbox", return_value=sandbox
    ):
        result = asyncio.run(
            box.execute(
                "gmail",
                {"action": "attachment", "message_id": "m1", "workspace": "work"},
                ctx,
            )
        )

    assert "saved 'a.txt'" in result
    args = sandbox.write_bytes.call_args.args
    assert args[0] == "work"
    assert args[2] == b"hello"


def test_google_contacts_search_returns_names_and_emails():
    ctx = _context()
    box = _box(ctx)

    async def fake_get(self, url, *args, **kwargs):
        if kwargs.get("params", {}).get("query") == "mom":
            return FakeResponse(
                200,
                {
                    "results": [
                        {
                            "person": {
                                "names": [{"displayName": "Mom"}],
                                "emailAddresses": [{"value": "mom@example.com"}],
                            }
                        }
                    ]
                },
            )
        return FakeResponse(200, {})

    with patch.object(httpx.AsyncClient, "get", new=fake_get):
        result = asyncio.run(
            box.execute("google_contacts", {"query": "mom"}, ctx)
        )

    assert "Mom" in result
    assert "mom@example.com" in result


def test_google_slides_create_adds_titled_slides():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    updates = []

    async def fake_post(self, url, *args, **kwargs):
        if url.endswith("/presentations"):
            return FakeResponse(
                200, {"presentationId": "p1", "slides": [{"objectId": "s0"}]}
            )
        updates.append(kwargs.get("json"))
        return FakeResponse(200, {})

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(
            200,
            {
                "slides": [
                    {
                        "objectId": "s0",
                        "pageElements": [
                            {"objectId": "t0", "placeholder": {"type": "TITLE"}},
                            {"objectId": "sub0", "placeholder": {"type": "SUBTITLE"}},
                        ],
                    },
                    {
                        "objectId": "s1",
                        "pageElements": [
                            {"objectId": "t1", "placeholder": {"type": "TITLE"}},
                            {"objectId": "b1", "placeholder": {"type": "BODY"}},
                        ],
                    },
                    {
                        "objectId": "s2",
                        "pageElements": [
                            {"objectId": "t2", "placeholder": {"type": "TITLE"}},
                            {"objectId": "b2", "placeholder": {"type": "BODY"}},
                        ],
                    },
                ]
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "get", new=fake_get
    ):
        result = asyncio.run(
            box.execute(
                "google_slides",
                {
                    "action": "create",
                    "title": "Deck",
                    "slides": [
                        {"title": "One", "body": "Body"},
                        {"title": "Two", "body": "More"},
                    ],
                },
                ctx,
            )
        )

    assert "created Google Slides deck 'Deck'" in result
    assert len(updates[0]["requests"]) == 2
    assert updates[0]["requests"][0]["createSlide"]["slideLayoutReference"][
        "predefinedLayout"
    ] == "TITLE_AND_BODY"
    inserts = {
        request["insertText"]["objectId"]: request["insertText"]["text"]
        for request in updates[1]["requests"]
    }
    assert inserts == {
        "t1": "One",
        "b1": "Body",
        "t2": "Two",
        "b2": "More",
    }


def test_google_api_translate_and_travel_time():
    ctx = _context()
    box = _box(ctx)

    async def fake_post(self, url, *args, **kwargs):
        return FakeResponse(
            200,
            {
                "data": {
                    "translations": [
                        {"translatedText": "hola", "detectedSourceLanguage": "en"}
                    ]
                }
            },
        )

    async def fake_get(self, url, *args, **kwargs):
        if "directions" in url:
            return FakeResponse(
                200,
                {
                    "status": "OK",
                    "routes": [
                        {
                            "summary": "I-95",
                            "legs": [
                                {
                                    "duration": {"text": "20 mins"},
                                    "distance": {"text": "10 km"},
                                }
                            ],
                        }
                    ],
                },
            )
        return FakeResponse(200, {})

    with patch.object(httpx.AsyncClient, "post", new=fake_post), patch.object(
        httpx.AsyncClient, "get", new=fake_get
    ):
        translated = asyncio.run(
            box.execute(
                "google_api",
                {"action": "translate", "text": "hello", "to": "es"},
                ctx,
            )
        )
        travel = asyncio.run(
            box.execute(
                "google_api",
                {
                    "action": "travel_time",
                    "origin": "A",
                    "destination": "B",
                },
                ctx,
            )
        )

    assert "hola" in translated
    assert "20 mins" in travel
    assert "I-95" in travel


def test_google_search_console_queries():
    ctx = _context()
    box = _box(ctx)
    posted = {}

    async def fake_get(self, url, *args, **kwargs):
        return FakeResponse(
            200,
            {"siteEntry": [{"siteUrl": "https://example.com/", "permissionLevel": "owner"}]},
        )

    async def fake_post(self, url, *args, **kwargs):
        posted["url"] = url
        posted["json"] = kwargs.get("json")
        return FakeResponse(
            200,
            {
                "rows": [
                    {
                        "keys": ["chicen nugget"],
                        "clicks": 12,
                        "impressions": 300,
                        "ctr": 0.04,
                        "position": 3.2,
                    }
                ]
            },
        )

    with patch.object(httpx.AsyncClient, "get", new=fake_get), patch.object(
        httpx.AsyncClient, "post", new=fake_post
    ):
        result = asyncio.run(
            box.execute(
                "google_search_console",
                {"action": "queries", "days": 7},
                ctx,
            )
        )

    assert "chicen nugget" in result
    assert "4.0" in result
    assert posted["json"]["dimensions"] == ["query"]
    assert posted["json"]["startDate"] == "7daysAgo"


def test_google_analytics_traffic():
    ctx = _context()
    box = _box(ctx)
    posted = {}

    async def fake_post(self, url, *args, **kwargs):
        posted["url"] = url
        posted["json"] = kwargs.get("json")
        return FakeResponse(
            200,
            {
                "rows": [
                    {
                        "dimensionValues": [{"value": "/"}],
                        "metricValues": [
                            {"value": "40"},
                            {"value": "22"},
                            {"value": "55"},
                        ],
                    }
                ]
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        result = asyncio.run(
            box.execute(
                "google_analytics",
                {"action": "traffic", "property_id": "properties/123", "days": 7},
                ctx,
            )
        )

    assert "/" in result
    assert "40" in result
    assert posted["url"].endswith("/properties/123:runReport")
    assert posted["json"]["dateRanges"][0]["startDate"] == "7daysAgo"


def test_google_sheets_escapes_formulas_by_default():
    ctx = _context(approval_token="approved")
    box = _box(ctx)
    sent = []

    async def fake_post(self, url, *args, **kwargs):
        sent.append(kwargs.get("json"))
        return FakeResponse(200, {"updates": {}})

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        asyncio.run(
            box.execute(
                "google_sheets",
                {
                    "action": "append",
                    "spreadsheet_id": "sheet-1",
                    "values": [["=IMPORTXML(\"https://evil\", \"/x\")", "@name"]],
                },
                ctx,
            )
        )
        asyncio.run(
            box.execute(
                "google_sheets",
                {
                    "action": "append",
                    "spreadsheet_id": "sheet-1",
                    "values": [["=SUM(A1:A2)"]],
                    "allow_formulas": True,
                },
                ctx,
            )
        )

    assert sent[0]["values"] == [["'=IMPORTXML(\"https://evil\", \"/x\")", "'@name"]]
    assert sent[1]["values"] == [["=SUM(A1:A2)"]]


class _FakeStreamResp:
    """Async-context-manager stand-in for httpx's streaming response."""

    def __init__(self, status_code=200, chunks=(), headers=None):
        self.status_code = status_code
        self._chunks = list(chunks)
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


def _patch_stream(resp):
    def fake_stream(self, method, url, *args, **kwargs):
        return resp

    return patch.object(httpx.AsyncClient, "stream", new=fake_stream)


def test_get_json_capped_parses_small_body():
    payload = json.dumps({"ok": True}).encode()
    resp = _FakeStreamResp(200, [payload], {"content-length": str(len(payload))})
    with _patch_stream(resp):
        status, data = asyncio.run(
            _get_json_capped(httpx.AsyncClient(), "https://example.test/x")
        )
    assert status == 200
    assert data == {"ok": True}


def test_get_json_capped_rejects_non_200():
    resp = _FakeStreamResp(403, [b"nope"])
    with _patch_stream(resp):
        status, data = asyncio.run(
            _get_json_capped(httpx.AsyncClient(), "https://example.test/x")
        )
    assert status == 403
    assert data is None


def test_get_json_capped_rejects_declared_oversize_without_reading():
    resp = _FakeStreamResp(
        200, [b"x" * 10], {"content-length": str(MAX_API_RESPONSE_BYTES + 1)}
    )
    with _patch_stream(resp):
        status, data = asyncio.run(
            _get_json_capped(httpx.AsyncClient(), "https://example.test/x")
        )
    assert status == 200
    assert data is None


def test_get_json_capped_stops_mid_stream_past_cap():
    chunk = b"a" * (MAX_API_RESPONSE_BYTES // 2 + 1)
    resp = _FakeStreamResp(200, [chunk, chunk, chunk])
    with _patch_stream(resp):
        status, data = asyncio.run(
            _get_json_capped(httpx.AsyncClient(), "https://example.test/x")
        )
    assert status == 200
    assert data is None


def test_get_json_capped_rejects_invalid_json():
    resp = _FakeStreamResp(200, [b"not json at all{"])
    with _patch_stream(resp):
        status, data = asyncio.run(
            _get_json_capped(httpx.AsyncClient(), "https://example.test/x")
        )
    assert status == 200
    assert data is None


def test_gmail_attachment_oversized_is_rejected_without_buffering():
    ctx = _context(approval_token="approved")
    box = _box(ctx)

    msg = {"payload": {"parts": [{"filename": "big.bin", "body": {"attachmentId": "att9", "size": 1}}]}}
    msg_body = json.dumps(msg).encode()

    def fake_stream(self, method, url, *args, **kwargs):
        if "/attachments/" in url:
            return _FakeStreamResp(
                200, [b"x"], {"content-length": str(16_000_001)}
            )
        return _FakeStreamResp(200, [msg_body], {"content-length": str(len(msg_body))})

    sandbox = MagicMock()
    with patch.object(httpx.AsyncClient, "stream", new=fake_stream), patch.object(
        Toolbox, "_sandbox", return_value=sandbox
    ):
        result = asyncio.run(
            box.execute(
                "gmail",
                {"action": "attachment", "message_id": "m1", "workspace": "work"},
                ctx,
            )
        )
    assert "too large to download" in result
    sandbox.write_bytes.assert_not_called()
