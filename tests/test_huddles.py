import asyncio
from unittest.mock import AsyncMock, patch

from bot.db import Database
from bot.features import huddles


def test_latest_huddle_picks_newest_with_transcript():
    async def fake_call(http, method, token, cookie, **fields):
        assert method == "huddles.history"
        return {
            "ok": True,
            "huddles": [
                {"id": "H1", "date_start": 100, "transcript_file_id": "F1"},
                {"id": "H2", "date_start": 200, "transcript_file_id": ""},
                {"id": "H3", "date_start": 300, "transcript_file_id": "F3"},
            ],
        }

    with patch.object(huddles, "_call", new=fake_call):
        huddle = asyncio.run(
            huddles.latest_huddle(AsyncMock(), "xoxc-token", "cookie", "C1")
        )
    assert huddle is not None
    assert huddle["id"] == "H3"


def test_fetch_transcript_resolves_canvas_and_lines():
    async def fake_call(http, method, token, cookie, **fields):
        assert method == "files.info"
        if fields["file"] == "CANVAS":
            return {"ok": True, "file": {"huddle_transcript_file_id": "TX"}}
        if fields["file"] == "TX":
            return {
                "ok": True,
                "file": {
                    "huddle_transcription": {
                        "lines": [
                            {"user_id": "U1", "start_time_ms": 0, "contents": "hi"},
                            {"user_id": "U2", "start_time_ms": 5000, "contents": "yo"},
                        ]
                    }
                },
            }
        raise AssertionError(fields)

    with patch.object(huddles, "_call", new=fake_call):
        lines = asyncio.run(
            huddles.fetch_transcript(
                AsyncMock(),
                "xoxc-token",
                "cookie",
                {"transcript_file_id": "CANVAS"},
            )
        )
    assert [line["contents"] for line in lines] == ["hi", "yo"]


def test_format_transcript_merges_consecutive_speakers():
    lines = [
        {"user_id": "U1", "start_time_ms": 0, "contents": "hello"},
        {"user_id": "U1", "start_time_ms": 5000, "contents": "again"},
        {"user_id": "U2", "start_time_ms": 65000, "contents": "bye"},
    ]

    async def fake_user_info(client, user_id):
        return {"profile": {"display_name": "alice" if user_id == "U1" else "bob"}}

    with patch.object(huddles, "user_info", new=fake_user_info):
        text = asyncio.run(huddles.format_transcript(lines, AsyncMock()))
    assert "*alice* [00:00]: hello again" in text
    assert "*bob* [01:05]: bye" in text


def test_credentials_require_xoxc_and_cookie(monkeypatch):
    from types import SimpleNamespace
    from bot.runtime import runtime

    monkeypatch.setattr(
        runtime,
        "settings",
        SimpleNamespace(
            slack_web_token="xoxb-nope",
            slack_user_token="xoxp-nope",
            slack_web_cookie="",
            slack_user_cookie="",
        ),
    )
    assert huddles._credentials() is None


def test_cmd_huddle_disarms_broadcasts_in_summary(tmp_path, monkeypatch):
    """A participant typing <!channel> must not ping anyone via the summary."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot.runtime import runtime

    db = Database(str(tmp_path / "huddle.db"))
    db.init()
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, SimpleNamespace(
        slack_web_token="xoxc-x",
        slack_web_cookie="d=y",
        slack_user_token="",
        slack_user_cookie="",
        owner_user_id="U_OWNER",
        private_access=lambda user: user == "U_OWNER",
    )
    posted = []

    async def fake_ephemeral(client, channel, user, text, **kw):
        posted.append(text)
        return True

    try:
        monkeypatch.setattr(huddles, "post_ephemeral", fake_ephemeral)
        monkeypatch.setattr(
            huddles,
            "latest_huddle",
            AsyncMock(return_value={"date_start": 1700000000, "transcript_file_id": "F1"}),
        )
        monkeypatch.setattr(
            huddles, "fetch_transcript", AsyncMock(return_value=[{"user_id": "U2", "contents": "hi"}])
        )

        async def fake_user_info(client, user_id):
            return {"profile": {"display_name": "bob"}}

        monkeypatch.setattr(huddles, "user_info", fake_user_info)
        monkeypatch.setattr(
            huddles,
            "summarize",
            AsyncMock(return_value="everyone said <!channel> and <@U999> loudly"),
        )
        asyncio.run(
            huddles.cmd_huddle(
                AsyncMock(),
                {"channel_id": "C1", "user_id": "U_OWNER", "text": ""},
                AsyncMock(),
            )
        )
        summary = posted[-1]
        assert "<!channel>" not in summary
        assert "@channel" in summary
    finally:
        runtime.db, runtime.settings = old


def test_format_transcript_escapes_display_name():
    lines = [{"user_id": "U1", "start_time_ms": 0, "contents": "hi"}]

    async def fake_user_info(client, user_id):
        return {"profile": {"display_name": "evil <!channel> <@U999>"}}

    with patch.object(huddles, "user_info", new=fake_user_info):
        text = asyncio.run(huddles.format_transcript(lines, AsyncMock()))
    assert "<!channel>" not in text and "<@U999>" not in text
    assert "&lt;!channel&gt;" in text and "&lt;@U999&gt;" in text
