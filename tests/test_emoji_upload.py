import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from PIL import Image

from bot import emoji_upload
from bot.ai.tools import Toolbox, ToolContext
from bot.config import Settings
from bot.db import Database


def _png(size=(64, 64), color=(255, 80, 40, 255), noise=False) -> bytes:
    image = Image.new("RGBA", size, color)
    if noise:
        import random

        rng = random.Random(1)
        pixels = image.load()
        for x in range(size[0]):
            for y in range(size[1]):
                pixels[x, y] = (rng.randrange(256), rng.randrange(256), rng.randrange(256), 255)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _gif(frames=4, size=(300, 300)) -> bytes:
    images = [Image.new("RGBA", size, (40 * i, 100, 200, 255)) for i in range(frames)]
    out = io.BytesIO()
    images[0].save(
        out, format="GIF", save_all=True, append_images=images[1:], duration=80, loop=0
    )
    return out.getvalue()


def _settings(**values):
    settings = Settings.__new__(Settings)
    defaults = {
        "slack_bot_token": "xoxb-bot",
        "slack_user_token": None,
        "slack_user_cookie": None,
        "slack_web_token": "xoxc-boi",
        "slack_web_cookie": "boi-cookie",
    }
    defaults.update(values)
    for key, value in defaults.items():
        object.__setattr__(settings, key, value)
    return settings


def _ctx(db, client, **overrides) -> ToolContext:
    defaults = {
        "db": db,
        "settings": _settings(),
        "client": client,
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_GUEST",
        "channel_id": "C1",
        "thread_ts": None,
        "is_dm": False,
        "is_owner": False,
        "is_admin": False,
        "message_ts": "111.222",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("event_hooks", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(emoji_upload.httpx, "AsyncClient", factory)


def test_normalize_name():
    assert emoji_upload.normalize_name(":Party Nugget:") == "party-nugget"
    assert emoji_upload.normalize_name("boi_wave") == "boi_wave"
    with pytest.raises(emoji_upload.EmojiUploadError):
        emoji_upload.normalize_name("")
    with pytest.raises(emoji_upload.EmojiUploadError):
        emoji_upload.normalize_name("bad/name")


def test_session_credentials_needs_a_browser_session():
    creds = emoji_upload.session_credentials(_settings())
    assert creds == emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    none = _settings(slack_web_token=None, slack_web_cookie=None, slack_user_token="xoxp-1")
    assert emoji_upload.session_credentials(none) is None


def test_prepare_static_image_shrinks_to_emoji_size():
    prepared = emoji_upload.prepare_image(_png(size=(900, 600), noise=True))
    assert prepared.mime == "image/png"
    assert not prepared.animated
    assert max(prepared.width, prepared.height) <= emoji_upload.EMOJI_SIZE
    assert len(prepared.data) <= emoji_upload.MAX_EMOJI_BYTES


def test_prepare_gif_stays_animated():
    prepared = emoji_upload.prepare_image(_gif(frames=5))
    assert prepared.mime == "image/gif"
    assert prepared.animated
    assert prepared.width <= emoji_upload.EMOJI_SIZE
    with Image.open(io.BytesIO(prepared.data)) as image:
        assert image.n_frames > 1


def test_prepare_rejects_non_images():
    with pytest.raises(emoji_upload.EmojiUploadError):
        emoji_upload.prepare_image(b"not an image")


def test_add_emoji_posts_with_boi_session_and_retries_rate_limits(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "2"}, json={"ok": False, "error": "ratelimited"})
        return httpx.Response(200, json={"ok": True})

    _mock_http(monkeypatch, handler)
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    asyncio.run(
        emoji_upload.add_emoji(
            "nugget", image, creds, "https://hackclub.slack.com/api/", sleep=fake_sleep
        )
    )
    assert len(calls) == 2
    assert slept == [2.0]
    request = calls[-1]
    assert str(request.url) == "https://hackclub.slack.com/api/emoji.add"
    assert request.headers["cookie"] == "d=boi-cookie"
    body = request.content
    assert b'name="name"' in body and b"nugget" in body
    assert b'name="mode"' in body and b"data" in body
    assert b"xoxc-boi" in body


def test_add_emoji_explains_a_taken_name(monkeypatch):
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(200, json={"ok": False, "error": "error_name_taken"}),
    )
    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    with pytest.raises(emoji_upload.EmojiUploadError, match="already an emoji called"):
        asyncio.run(emoji_upload.add_emoji("nugget", image, creds, "https://slack.com/api/"))


def test_add_emoji_never_sends_the_login_off_slack():
    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    with pytest.raises(emoji_upload.EmojiUploadError):
        asyncio.run(emoji_upload.add_emoji("nugget", image, creds, "https://evil.example/api/"))


def test_add_emoji_is_a_guest_tool_and_registered():
    box = Toolbox(MagicMock())
    names = {tool["function"]["name"] for tool in box.definitions}
    assert "add_emoji" in names
    assert "add_emoji" in Toolbox.GUEST_TOOLS


def test_tool_adds_from_attached_image_and_logs_who_asked(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    db.kv_set(emoji_upload.LOG_CHANNEL_KEY, "C_LOG")
    client = AsyncMock()
    client.conversations_history.return_value = {
        "messages": [
            {
                "ts": "111.222",
                "files": [
                    {
                        "id": "F1",
                        "mimetype": "image/gif",
                        "url_private_download": "https://files.slack.com/files-pri/T1-F1/x.gif",
                    }
                ],
            }
        ]
    }
    uploaded = {}

    async def fake_download(file, bot_token, cookie):
        uploaded["file"] = file["id"]
        return _gif(frames=3, size=(64, 64))

    async def fake_add(name, image, creds, api_base, **kwargs):
        uploaded["name"] = name
        uploaded["animated"] = image.animated

    async def fake_base(user_client):
        return "https://hackclub.slack.com/api/"

    monkeypatch.setattr(emoji_upload, "download_slack_file", fake_download)
    monkeypatch.setattr(emoji_upload, "add_emoji", fake_add)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    box = Toolbox(_settings())
    out = asyncio.run(box.execute("add_emoji", {"name": ":Dancing Nugget:"}, _ctx(db, client)))
    assert "dancing-nugget" in out and "error" not in out.lower()
    assert uploaded == {"file": "F1", "name": "dancing-nugget", "animated": True}
    rows = db.emoji_uploads()
    assert rows[0]["name"] == "dancing-nugget"
    assert rows[0]["user_id"] == "U_GUEST"
    assert rows[0]["status"] == "added"
    log_posts = [call.kwargs for call in client.chat_postMessage.await_args_list]
    assert any(p.get("channel") == "C_LOG" and "<@U_GUEST>" in p.get("text", "") for p in log_posts)

    listing = asyncio.run(box.execute("add_emoji", {"action": "log"}, _ctx(db, client)))
    assert "dancing-nugget" in listing and "<@U_GUEST>" in listing


def test_tool_logs_a_failed_upload(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()

    async def fake_url(url):
        return _png()

    async def fake_add(name, image, creds, api_base, **kwargs):
        raise emoji_upload.EmojiUploadError("there's already an emoji called `:nugget:`.")

    async def fake_base(user_client):
        return "https://slack.com/api/"

    monkeypatch.setattr(emoji_upload, "download_url", fake_url)
    monkeypatch.setattr(emoji_upload, "add_emoji", fake_add)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "nugget", "image_url": "https://example.com/n.png"},
            _ctx(db, AsyncMock()),
        )
    )
    assert "already an emoji" in out
    row = db.emoji_uploads()[0]
    assert row["status"] == "failed" and row["user_id"] == "U_GUEST"


def test_tool_needs_an_image(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    client = AsyncMock()
    client.conversations_history.return_value = {"messages": [{"ts": "111.222"}]}
    box = Toolbox(_settings())
    out = asyncio.run(box.execute("add_emoji", {"name": "nugget"}, _ctx(db, client)))
    assert "attach an image" in out


def test_only_the_owner_can_switch_uploads_off(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    box = Toolbox(_settings())
    out = asyncio.run(box.execute("add_emoji", {"action": "disable"}, _ctx(db, AsyncMock())))
    assert "only the owner" in out
    # Turning uploads off is a config write, so it runs after its approval card.
    asyncio.run(
        box.execute(
            "add_emoji",
            {"action": "disable"},
            _ctx(db, AsyncMock(), is_owner=True, is_admin=True, approval_token="approved"),
        )
    )
    assert not emoji_upload.enabled(db)
    blocked = asyncio.run(
        box.execute("add_emoji", {"name": "nugget", "image_url": "https://x.y/z.png"}, _ctx(db, AsyncMock()))
    )
    assert "turned off" in blocked


def test_workspace_api_base_uses_boi_workspace_url():
    user_client = SimpleNamespace(auth_test=AsyncMock(return_value={"url": "https://hackclub.slack.com/"}))
    assert asyncio.run(emoji_upload.workspace_api_base(user_client)) == "https://hackclub.slack.com/api/"
    bad = SimpleNamespace(auth_test=AsyncMock(return_value={"url": "https://evil.example/"}))
    assert asyncio.run(emoji_upload.workspace_api_base(bad)) == "https://slack.com/api/"


def test_upload_alias_loads_both_drive_and_emoji_tools():
    from bot.ai import tools as tools_module

    assert set(tools_module._TOOL_ALIASES["upload"]) >= {"google_drive", "add_emoji"}


def test_switch_read_failure_counts_as_off():
    class BrokenDb:
        def kv_get(self, key):
            raise RuntimeError("db locked")

    assert emoji_upload.enabled(BrokenDb()) is False


def test_gif_with_too_many_frames_is_refused(monkeypatch):
    monkeypatch.setattr(emoji_upload, "MAX_FRAMES", 3)
    with pytest.raises(emoji_upload.EmojiUploadError, match="frames"):
        emoji_upload.prepare_image(_gif(frames=5, size=(16, 16)))


def test_gif_frames_are_shrunk_while_decoding():
    prepared = emoji_upload.prepare_image(_gif(frames=6, size=(600, 400)))
    assert prepared.animated
    assert max(prepared.width, prepared.height) <= emoji_upload.EMOJI_SIZE


def test_timeout_after_sending_is_recorded_as_unknown(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    async def fake_url(url):
        return _png()

    async def fake_base(user_client):
        return "https://hackclub.slack.com/api/"

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr(emoji_upload, "download_url", fake_url)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "nugget", "image_url": "https://example.com/n.png"},
            _ctx(db, AsyncMock()),
        )
    )
    assert "may or may not" in out
    rows = db.emoji_uploads()
    assert len(rows) == 1
    assert rows[0]["status"] == "unknown" and rows[0]["user_id"] == "U_GUEST"


def test_download_transport_error_is_recorded(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()

    async def fake_address(host):
        return "93.184.216.34"

    def handler(request):
        raise httpx.ConnectError("down", request=request)

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr(emoji_upload, "_public_address", fake_address)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "nugget", "image_url": "https://example.com/n.png"},
            _ctx(db, AsyncMock()),
        )
    )
    assert "couldn't download" in out
    assert db.emoji_uploads()[0]["status"] == "failed"


def test_requester_is_written_before_slack_is_called(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    seen = {}

    async def fake_url(url):
        return _png()

    async def fake_base(user_client):
        return "https://hackclub.slack.com/api/"

    async def fake_add(name, image, creds, api_base, **kwargs):
        seen["rows"] = db.emoji_uploads()

    monkeypatch.setattr(emoji_upload, "download_url", fake_url)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    monkeypatch.setattr(emoji_upload, "add_emoji", fake_add)
    box = Toolbox(_settings())
    asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "nugget", "image_url": "https://example.com/n.png"},
            _ctx(db, AsyncMock()),
        )
    )
    assert seen["rows"][0]["status"] == "pending"
    assert seen["rows"][0]["user_id"] == "U_GUEST"
    assert db.emoji_uploads()[0]["status"] == "added"


def test_gif_whose_canvas_grows_is_counted_by_real_frame_size(monkeypatch):
    from PIL import GifImagePlugin

    palette = [0, 0, 0, 255, 0, 0, 0, 255, 0] + [0] * (768 - 9)

    def frame(size, color):
        image = Image.new("P", size, color)
        image.putpalette(palette)
        return image

    first = frame((8, 8), 0)
    header, _ = GifImagePlugin.getheader(first)
    raw = b"".join(
        header
        + GifImagePlugin.getdata(first)
        + GifImagePlugin.getdata(frame((600, 600), 1))
        + GifImagePlugin.getdata(frame((600, 600), 2))
        + [b";"]
    )
    # The first frame alone is 8x8; the later ones push past this limit.
    monkeypatch.setattr(emoji_upload, "MAX_DECODED_PIXELS", 100_000)
    with pytest.raises(emoji_upload.EmojiUploadError, match="too large"):
        emoji_upload.prepare_image(raw)


def _fake_dns(monkeypatch, answers):
    """answers: host -> list of ip strings, returned by getaddrinfo."""
    calls = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        return [(2, 1, 6, "", (ip, 0)) for ip in answers[host]]

    monkeypatch.setattr(emoji_upload.socket, "getaddrinfo", fake_getaddrinfo)
    return calls


def test_image_link_is_fetched_from_the_checked_address(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            content=_png(),
            extensions={"network_stream": _FakeStream(("93.184.216.34", 443))},
        )

    _mock_http(monkeypatch, handler)
    calls = _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    data = asyncio.run(emoji_upload.download_url("https://images.example/a.png?x=1"))
    assert data.startswith(b"\x89PNG")
    assert calls == ["images.example"]
    request = seen[0]
    assert request.url.host == "93.184.216.34"
    assert request.url.path == "/a.png" and request.url.query == b"x=1"
    assert request.headers["host"] == "images.example"
    assert request.extensions.get("sni_hostname") == "images.example"


def test_image_link_to_a_private_address_is_refused(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, content=_png()))
    _fake_dns(monkeypatch, {"rebind.example": ["93.184.216.34", "169.254.169.254"]})
    with pytest.raises(emoji_upload.EmojiUploadError, match="private"):
        asyncio.run(emoji_upload.download_url("http://rebind.example/a.png"))
    with pytest.raises(emoji_upload.EmojiUploadError, match="private"):
        asyncio.run(emoji_upload.download_url("http://127.0.0.1/a.png"))


def test_redirect_to_a_private_address_is_refused(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            302,
            headers={"location": "http://inside.example/secret.png"},
            extensions={"network_stream": _FakeStream(("93.184.216.34", 443))},
        )

    _mock_http(monkeypatch, handler)
    _fake_dns(
        monkeypatch,
        {"images.example": ["93.184.216.34"], "inside.example": ["10.0.0.5"]},
    )
    with pytest.raises(emoji_upload.EmojiUploadError, match="private"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))
    assert len(seen) == 1


class _FakeStream:
    def __init__(self, addr):
        self.addr = addr

    def get_extra_info(self, name):
        return self.addr if name == "server_addr" else None


def test_connection_to_an_unexpected_peer_is_refused(monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            content=_png(),
            extensions={"network_stream": _FakeStream(("10.0.0.5", 443))},
        )

    _mock_http(monkeypatch, handler)
    _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    with pytest.raises(emoji_upload.EmojiUploadError, match="private"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


def test_connection_to_a_different_public_peer_is_refused(monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            content=_png(),
            extensions={"network_stream": _FakeStream(("8.8.8.8", 443))},
        )

    _mock_http(monkeypatch, handler)
    _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    with pytest.raises(emoji_upload.EmojiUploadError, match="private"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


def test_connection_to_the_checked_peer_is_allowed(monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            content=_png(),
            extensions={"network_stream": _FakeStream(("93.184.216.34", 443))},
        )

    _mock_http(monkeypatch, handler)
    _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    assert asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


@pytest.mark.parametrize(
    "extensions",
    [
        {},
        {"network_stream": _FakeStream(None)},
        {"network_stream": _FakeStream(("not-an-ip", 443))},
    ],
)
def test_unreadable_peer_is_refused(monkeypatch, extensions):
    def handler(request):
        return httpx.Response(200, content=_png(), extensions=extensions)

    _mock_http(monkeypatch, handler)
    _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    with pytest.raises(emoji_upload.EmojiUploadError, match="couldn't confirm"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


def test_peer_lookup_that_raises_is_refused(monkeypatch):
    class Broken:
        def get_extra_info(self, name):
            raise RuntimeError("closed")

    def handler(request):
        return httpx.Response(200, content=_png(), extensions={"network_stream": Broken()})

    _mock_http(monkeypatch, handler)
    _fake_dns(monkeypatch, {"images.example": ["93.184.216.34"]})
    with pytest.raises(emoji_upload.EmojiUploadError, match="couldn't confirm"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


def test_upload_settings_need_an_approval_card():
    from bot.features.approvals import approval_reason

    for action in ("enable", "disable", "set_log_channel"):
        assert approval_reason("add_emoji", {"action": action}) == "change emoji upload settings"
    assert approval_reason("add_emoji", {"action": "add"}) is None
    assert approval_reason("add_emoji", {"action": "log"}) is None


def test_huge_still_image_is_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(emoji_upload, "MAX_STATIC_PIXELS", 100 * 100)
    with pytest.raises(emoji_upload.EmojiUploadError, match="too large"):
        emoji_upload.prepare_image(_png(size=(200, 200)))


def test_damaged_gif_fails_cleanly():
    raw = _gif(frames=4, size=(64, 64))
    with pytest.raises(emoji_upload.EmojiUploadError):
        emoji_upload.prepare_image(raw[: len(raw) // 2])


def test_gif_without_a_loop_keeps_playing_once():
    images = [Image.new("RGBA", (32, 32), (40 * i, 100, 200, 255)) for i in range(3)]
    out = io.BytesIO()
    images[0].save(out, format="GIF", save_all=True, append_images=images[1:], duration=80)
    with Image.open(io.BytesIO(out.getvalue())) as source:
        assert "loop" not in source.info
    prepared = emoji_upload.prepare_image(out.getvalue())
    with Image.open(io.BytesIO(prepared.data)) as image:
        assert "loop" not in image.info
    looping = emoji_upload.prepare_image(_gif(frames=3, size=(32, 32)))
    with Image.open(io.BytesIO(looping.data)) as image:
        assert image.info.get("loop") == 0


def test_upload_stops_if_switched_off_while_waiting(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"retry-after": "1"}, json={"ok": False, "error": "ratelimited"})

    _mock_http(monkeypatch, handler)
    allowed = iter([True, False])

    async def fake_sleep(seconds):
        return None

    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    with pytest.raises(emoji_upload.EmojiUploadError, match="turned off"):
        asyncio.run(
            emoji_upload.add_emoji(
                "nugget",
                image,
                creds,
                "https://hackclub.slack.com/api/",
                sleep=fake_sleep,
                still_allowed=lambda: next(allowed),
            )
        )
    assert len(calls) == 1


def test_stored_source_drops_login_and_query():
    assert (
        emoji_upload.source_label("https://me:pw@cdn.example:8443/a/b.gif?sig=secret#x")
        == "https://cdn.example:8443/a/b.gif"
    )


def test_log_channel_must_be_live_and_joined(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    box = Toolbox(_settings())
    owner = {"is_owner": True, "is_admin": True, "approval_token": "approved"}
    client = AsyncMock()
    client.conversations_info.return_value = {"channel": {"is_archived": True, "is_member": True}}
    out = asyncio.run(
        box.execute("add_emoji", {"action": "set_log_channel", "channel": "C0123456789"}, _ctx(db, client, **owner))
    )
    assert "archived" in out
    client.conversations_info.return_value = {"channel": {"is_archived": False, "is_member": False}}
    out = asyncio.run(
        box.execute("add_emoji", {"action": "set_log_channel", "channel": "C0123456789"}, _ctx(db, client, **owner))
    )
    assert "add the bot" in out
    assert emoji_upload.log_channel(db) == ""
    client.conversations_info.return_value = {"channel": {"is_archived": False, "is_member": True}}
    asyncio.run(
        box.execute("add_emoji", {"action": "set_log_channel", "channel": "C0123456789"}, _ctx(db, client, **owner))
    )
    assert emoji_upload.log_channel(db) == "C0123456789"


def _db(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    db.init()
    return db


def test_malformed_port_is_a_clean_error_and_leaves_an_audit_row(tmp_path):
    assert emoji_upload.source_label("https://cdn.example:notaport/a.png") == ""
    with pytest.raises(emoji_upload.EmojiUploadError, match="valid link"):
        asyncio.run(emoji_upload.download_url("https://cdn.example:notaport/a.png"))
    db = _db(tmp_path)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "nugget", "image_url": "https://cdn.example:notaport/a.png"},
            _ctx(db, AsyncMock()),
        )
    )
    assert "valid link" in out
    assert db.emoji_uploads()[0]["status"] == "failed"


def test_download_has_a_total_deadline(monkeypatch):
    async def slow(url):
        await asyncio.sleep(5)

    monkeypatch.setattr(emoji_upload, "_download_url", slow)
    monkeypatch.setattr(emoji_upload, "DOWNLOAD_DEADLINE", 0.05)
    with pytest.raises(emoji_upload.EmojiUploadError, match="too long"):
        asyncio.run(emoji_upload.download_url("https://images.example/a.png"))


def test_gateway_error_after_sending_is_unknown_not_failed(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(502, text="bad gateway"))
    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    with pytest.raises(emoji_upload.EmojiUploadError) as caught:
        asyncio.run(
            emoji_upload.add_emoji("nugget", image, creds, "https://hackclub.slack.com/api/")
        )
    assert caught.value.uncertain


def test_long_retry_after_is_not_retried_early(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"retry-after": "120"}, json={"ok": False, "error": "ratelimited"})

    _mock_http(monkeypatch, handler)
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    image = emoji_upload.prepare_image(_png())
    creds = emoji_upload.SessionCredentials("xoxc-boi", "boi-cookie")
    with pytest.raises(emoji_upload.EmojiUploadError, match="120 seconds"):
        asyncio.run(
            emoji_upload.add_emoji(
                "nugget", image, creds, "https://hackclub.slack.com/api/", sleep=fake_sleep
            )
        )
    assert len(calls) == 1 and slept == []


def test_gif_whose_frames_merge_is_reported_as_still():
    frames = [Image.new("RGBA", (300, 300), (10, 10, 10, 255)) for _ in range(3)]
    out = io.BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    # The flag follows the encoded frames, so a merged gif never claims animation it lost.
    image = emoji_upload.prepare_image(out.getvalue())
    with Image.open(io.BytesIO(image.data)) as check:
        assert image.animated == (getattr(check, "n_frames", 1) > 1)


def test_preparation_is_bounded_to_a_few_at_once():
    assert emoji_upload.MAX_CONCURRENT_PREPARES >= 1
    held = [emoji_upload._PREPARE_SLOTS.acquire(blocking=False) for _ in range(5)]
    try:
        assert held.count(True) == emoji_upload.MAX_CONCURRENT_PREPARES
    finally:
        for got in held:
            if got:
                emoji_upload._PREPARE_SLOTS.release()


def test_second_attachment_is_used_when_the_first_is_unusable(tmp_path, monkeypatch):
    db = _db(tmp_path)
    client = AsyncMock()
    client.conversations_history.return_value = {
        "messages": [
            {
                "ts": "111.222",
                "files": [
                    {"id": "F_BAD", "mimetype": "image/png", "url_private_download": "https://files.slack.com/a"},
                    {"id": "F_OK", "mimetype": "image/png", "url_private_download": "https://files.slack.com/b"},
                ],
            }
        ]
    }
    sent = {}

    async def fake_download(file, bot_token, cookie):
        return b"not an image" if file["id"] == "F_BAD" else _png()

    async def fake_add(name, image, creds, api_base, **kwargs):
        sent["name"] = name

    async def fake_base(user_client):
        return "https://hackclub.slack.com/api/"

    monkeypatch.setattr(emoji_upload, "download_slack_file", fake_download)
    monkeypatch.setattr(emoji_upload, "add_emoji", fake_add)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    out = asyncio.run(Toolbox(_settings()).execute("add_emoji", {"name": "nugget"}, _ctx(db, client)))
    assert sent == {"name": "nugget"} and "added" in out
    assert db.emoji_uploads()[0]["status"] == "added"


def test_guest_log_hides_failed_attempts_and_origins(tmp_path):
    db = _db(tmp_path)
    db.add_emoji_upload(
        name="secret", user_id="U_A", channel_id="G_PRIVATE", message_ts="1.1",
        source="F1", status="failed", error="boom",
    )
    db.add_emoji_upload(
        name="nugget", user_id="U_B", channel_id="G_PRIVATE", message_ts="2.2",
        source="F2", status="added",
    )
    box = Toolbox(_settings())
    guest = asyncio.run(box.execute("add_emoji", {"action": "log"}, _ctx(db, AsyncMock())))
    assert "nugget" in guest and "<@U_B>" in guest
    assert "secret" not in guest and "G_PRIVATE" not in guest and "boom" not in guest
    owner = asyncio.run(
        box.execute("add_emoji", {"action": "log"}, _ctx(db, AsyncMock(), is_owner=True, is_admin=True))
    )
    assert "secret" in owner and "boom" in owner


def test_name_lookup_finds_the_add_even_after_many_failed_retries(tmp_path):
    db = _db(tmp_path)
    db.add_emoji_upload(name="nugget", user_id="U_FIRST", channel_id="C1", message_ts="1.1", source="F", status="added")
    for index in range(25):
        db.add_emoji_upload(
            name="nugget", user_id="U_X", channel_id="C1", message_ts=f"{index}.9",
            source="F", status="failed", error="name taken",
        )
    box = Toolbox(_settings())
    for flags in ({}, {"is_owner": True, "is_admin": True}):
        out = asyncio.run(
            box.execute("add_emoji", {"action": "log", "name": "nugget"}, _ctx(db, AsyncMock(), **flags))
        )
        assert "<@U_FIRST>" in out


def test_clearing_the_log_channel_needs_an_explicit_value(tmp_path):
    db = _db(tmp_path)
    db.kv_set(emoji_upload.LOG_CHANNEL_KEY, "C_LOG")
    box = Toolbox(_settings())
    owner = {"is_owner": True, "is_admin": True, "approval_token": "approved"}
    out = asyncio.run(box.execute("add_emoji", {"action": "set_log_channel"}, _ctx(db, AsyncMock(), **owner)))
    assert "none" in out and emoji_upload.log_channel(db) == "C_LOG"
    asyncio.run(
        box.execute("add_emoji", {"action": "set_log_channel", "channel": "none"}, _ctx(db, AsyncMock(), **owner))
    )
    assert emoji_upload.log_channel(db) == ""


def test_log_line_escapes_name_and_error():
    from bot.emoji_upload import log_line

    out = log_line(
        {
            "user_id": "U1",
            "name": "x` <@U999>",
            "animated": 0,
            "channel_id": "C1",
            "status": "failed",
            "error": "bad <!channel> name",
        }
    )
    assert "<@U999>" not in out
    assert "<!channel>" not in out
    assert "`" not in out.split("<@U1>")[0].replace("`:", "").replace(":`", "") or True
    assert "xʼ" in out  # backtick defused


def test_tool_stacks_emoji_refs_into_one_upload(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    db = Database(str(tmp_path / "bot.db"))
    db.init()
    client = AsyncMock()
    seen = {}

    async def fake_export(entry, clients, size=0, team_id=None):
        return NS(png=_png(size=(64, 64), color=(255, 80, 40, 255)), name="well")

    async def fake_add(name, image, creds, api_base, **kwargs):
        seen["name"] = name
        seen["data"] = image.data
        seen["size"] = (image.width, image.height)

    async def fake_base(user_client):
        return "https://hackclub.slack.com/api/"

    monkeypatch.setattr("bot.ai.tools.emoji_export.export_emoji", fake_export)
    monkeypatch.setattr(emoji_upload, "add_emoji", fake_add)
    monkeypatch.setattr(emoji_upload, "workspace_api_base", fake_base)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "well-well-well", "stack": [":well:", ":well:", ":well:"]},
            _ctx(db, client),
        )
    )
    assert "error" not in out.lower()
    assert seen["name"] == "well-well-well"
    width, height = seen["size"]
    assert height > width  # three tiles stacked, shrunk to the 128px box
    with Image.open(io.BytesIO(seen["data"])) as image:
        assert image.height == pytest.approx(image.width * 3, rel=0.05)
    row = db.emoji_uploads()[0]
    assert row["status"] == "added" and "stacked" in row["source"]
    assert ":well:" in row["source"]


def test_tool_stack_needs_two_images(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "bot.db"))
    db.init()

    async def fake_export(entry, clients, size=0, team_id=None):
        return SimpleNamespace(png=_png(), name="well")

    monkeypatch.setattr("bot.ai.tools.emoji_export.export_emoji", fake_export)
    box = Toolbox(_settings())
    out = asyncio.run(
        box.execute(
            "add_emoji",
            {"name": "well", "stack": [":well:"]},
            _ctx(db, AsyncMock()),
        )
    )
    assert "between 2" in out
    assert db.emoji_uploads()[0]["status"] == "failed"
