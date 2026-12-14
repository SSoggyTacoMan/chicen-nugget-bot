import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import news
from bot.runtime import runtime

FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>First</title><link>https://example.com/1</link><guid>g1</guid></item>
<item><title>Second</title><link>https://example.com/2</link><guid>g2</guid></item>
<item><title>No guid</title><link>https://example.com/3</link></item>
<item><link>https://example.com/no-title</link><guid>g4</guid></item>
</channel></rss>"""


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "news.db"))
    db.init()
    return db


def test_parse_feed_reads_items_and_uses_link_as_guid():
    items = news._parse_feed(FEED)
    assert items == [
        {"guid": "g1", "title": "First", "link": "https://example.com/1"},
        {"guid": "g2", "title": "Second", "link": "https://example.com/2"},
        {"guid": "https://example.com/3", "title": "No guid", "link": "https://example.com/3"},
    ]


def test_parse_feed_rejects_empty_large_invalid_and_dtd_content():
    assert news._parse_feed(b"") == []
    assert news._parse_feed(b"x" * (news.MAX_FEED_BYTES + 1)) == []
    assert news._parse_feed(b"not xml") == []
    assert news._parse_feed(b'<!DOCTYPE rss [<!ENTITY x "y">]><rss/>') == []


def test_check_first_run_seeds_seen_and_later_returns_only_new(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        monkeypatch.setattr(
            news, "fetch_items", AsyncMock(return_value=news._parse_feed(FEED))
        )
        assert asyncio.run(news.check()) == []
        assert json.loads(db.kv_get(news.SEEN_KEY)) == ["g1", "g2", "https://example.com/3"]

        new_item = {"guid": "g3", "title": "Third", "link": "https://example.com/4"}
        monkeypatch.setattr(
            news,
            "fetch_items",
            AsyncMock(return_value=[new_item, news._parse_feed(FEED)[0]]),
        )
        assert asyncio.run(news.check()) == [new_item]
        assert "g3" in json.loads(db.kv_get(news.SEEN_KEY))

        db.kv_set(news.SEEN_KEY, "not json")
        assert asyncio.run(news.check()) == [new_item, news._parse_feed(FEED)[0]]
    finally:
        runtime.db = old


def test_check_without_a_database_or_items_is_a_no_op(tmp_path, monkeypatch):
    old = runtime.db
    runtime.db = None
    try:
        assert asyncio.run(news.check()) == []
    finally:
        runtime.db = old

    db = _db(tmp_path)
    runtime.db = db
    try:
        monkeypatch.setattr(news, "fetch_items", AsyncMock(return_value=[]))
        assert asyncio.run(news.check()) == []
    finally:
        runtime.db = old


def test_fetch_items_returns_parsed_content_and_handles_http_errors(monkeypatch):
    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(news, "public_http", FakeHttp)
    download = AsyncMock(return_value=(200, FEED, {}))
    monkeypatch.setattr(news, "_download_capped", download)
    assert len(asyncio.run(news.fetch_items())) == 3

    download.return_value = (500, FEED, {})
    assert asyncio.run(news.fetch_items()) == []

    download.side_effect = RuntimeError("offline")
    assert asyncio.run(news.fetch_items()) == []


def test_cmd_news_is_owner_only_and_reports_results(tmp_path, monkeypatch):
    db = _db(tmp_path)
    settings = SimpleNamespace(owner_user_id="U_OWNER")
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, settings
    try:
        ephemeral = AsyncMock()
        monkeypatch.setattr(news, "post_ephemeral", ephemeral)

        asyncio.run(
            news.cmd_news(
                AsyncMock(),
                {"user_id": "U1", "channel_id": "C1"},
                SimpleNamespace(),
            )
        )
        assert "only the owner" in ephemeral.await_args.args[3]

        monkeypatch.setattr(news, "check", AsyncMock(return_value=[]))
        asyncio.run(
            news.cmd_news(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "no new" in ephemeral.await_args.args[3]

        monkeypatch.setattr(
            news,
            "check",
            AsyncMock(
                return_value=[
                    {"guid": "g1", "title": "First", "link": "https://example.com/1"}
                ]
            ),
        )
        asyncio.run(
            news.cmd_news(
                AsyncMock(),
                {"user_id": "U_OWNER", "channel_id": "D1"},
                SimpleNamespace(),
            )
        )
        assert "<https://example.com/1|First>" in ephemeral.await_args.args[3]
    finally:
        runtime.db, runtime.settings = old


def test_tick_respects_the_enabled_flag_interval_and_posts_new_items(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    settings = SimpleNamespace(owner_user_id="U_OWNER")
    old = (runtime.db, runtime.settings, runtime.user_client, runtime.client)
    runtime.db, runtime.settings = db, settings
    runtime.user_client = None
    runtime.client = SimpleNamespace()
    try:
        monkeypatch.setattr(news, "_last_check", -1e9)
        asyncio.run(news.tick())
        assert news._last_check == -1e9

        db.kv_set("config:news", "true")
        db.kv_set("config:news_interval", "120")
        check = AsyncMock(return_value=[])
        post = AsyncMock()
        monkeypatch.setattr(news, "check", check)
        monkeypatch.setattr(news, "post", post)
        asyncio.run(news.tick())
        assert check.await_count == 1
        assert post.await_count == 0
        first_check = news._last_check

        asyncio.run(news.tick())
        assert check.await_count == 1  # throttled

        monkeypatch.setattr(news, "_last_check", -1e9)
        check.return_value = [
            {"guid": f"g{i}", "title": f"T{i}", "link": f"https://example.com/{i}"}
            for i in range(4)
        ]
        asyncio.run(news.tick())
        assert post.await_count == 1
        assert "(+1 more)" in post.await_args.args[2]
        assert first_check > 0
    finally:
        runtime.db, runtime.settings, runtime.user_client, runtime.client = old


def test_parse_feed_sanitizes_mrkdwn_delimiters_and_schemes():
    feed = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Evil &gt;title| &lt;https://evil.example|x&gt;</title><link>https://ok.example/a</link><guid>e1</guid></item>
<item><title>Bad scheme</title><link>javascript:alert(1)</link><guid>e2</guid></item>
<item><title>No link</title><link></link><guid>e3</guid></item>
</channel></rss>"""
    items = news._parse_feed(feed)
    by_guid = {item["guid"]: item for item in items}
    # mrkdwn delimiters stripped from the title
    assert by_guid["e1"]["title"] == "Evil title https://evil.examplex"
    assert by_guid["e1"]["link"] == "https://ok.example/a"
    # non-http(s) link dropped, title kept
    assert by_guid["e2"]["link"] == ""
    assert by_guid["e2"]["title"] == "Bad scheme"
    assert by_guid["e3"]["link"] == ""
    # rendering falls back to a plain bullet when there is no link
    assert news._line(by_guid["e2"]) == "• Bad scheme"
    assert news._line(by_guid["e1"]) == "• <https://ok.example/a|Evil title https://evil.examplex>"


def test_parse_feed_strips_link_delimiters():
    from bot.features import news

    xml = (
        "<rss><channel>"
        "<item><title>t</title><link>https://x.example/a&gt;|b>c</link><guid>g</guid></item>"
        "</channel></rss>"
    ).encode()
    items = news._parse_feed(xml)
    assert items[0]["link"] == "https://x.example/a|b>c".replace("|", "").replace(">", "")
    assert "<" not in items[0]["link"] and ">" not in items[0]["link"] and "|" not in items[0]["link"]
    line = news._line(items[0])
    # the rendered bullet must stay a single well-formed link
    assert line.count("<") == 1 and line.count("|") == 1
