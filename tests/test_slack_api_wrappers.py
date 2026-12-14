"""Tests for the thin slack_api wrappers and pure text helpers."""

from __future__ import annotations

import asyncio

from slack_sdk.errors import SlackApiError

from bot import slack_api
from bot.slack_api import (
    app_manage_url,
    attached_files_note,
    channel_info,
    clear_display_cache,
    ensure_public_member,
    ensure_usergroup_member,
    ensure_usergroup_not_member,
    error_code,
    granted_scopes,
    invite_to_channel,
    is_channel_member,
    is_slack_file_url,
    message_text,
    react,
    share_text,
    unreact,
    user_display,
    user_info,
    user_label,
    usergroup_members,
)


class FakeClient:
    """Records calls; each method can be overridden per test."""

    def __init__(self, token: str = "xoxb-test", **methods):
        self.token = token
        self.calls: list[tuple[str, dict]] = []
        for name, fn in methods.items():
            setattr(self, name, self._wrap(name, fn))

    def _wrap(self, name, fn):
        async def call(**kwargs):
            self.calls.append((name, kwargs))
            result = fn(**kwargs)
            if asyncio.iscoroutine(result):
                return await result
            return result

        return call

    def names(self):
        return [name for name, _ in self.calls]


def api_error(code: str) -> SlackApiError:
    return SlackApiError(f"boom: {code}", {"ok": False, "error": code})


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ pure helpers


def test_error_code_reads_slack_error_and_plain_exceptions():
    assert error_code(api_error("channel_not_found")) == "channel_not_found"
    assert error_code(ValueError("nope")) == "nope"


def test_is_slack_file_url_only_accepts_https_slack_hosts():
    assert is_slack_file_url("https://files.slack.com/files-pri/T1/x.png")
    assert is_slack_file_url("https://a.slack.com/foo")
    assert not is_slack_file_url("http://files.slack.com/x")
    assert not is_slack_file_url("https://files.slack.com.evil.com/x")
    assert not is_slack_file_url("https://user:pass@files.slack.com/x")
    assert not is_slack_file_url("https://example.com/x")
    assert not is_slack_file_url("")


def test_sniff_image_mime_magic_bytes():
    sniff = slack_api._sniff_image_mime
    assert sniff(b"\x89PNG\r\n\x1a\n" + b"0" * 8) == "image/png"
    assert sniff(b"\xff\xd8\xff\xe0" + b"0" * 8) == "image/jpeg"
    assert sniff(b"GIF89a" + b"0" * 8) == "image/gif"
    assert sniff(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert sniff(b"<html>not an image at all") is None
    assert sniff(b"short") is None


def test_looks_like_html_by_header_or_body():
    assert slack_api._looks_like_html(b"whatever", {"content-type": "text/html; charset=utf-8"})
    assert slack_api._looks_like_html(b"  <!DOCTYPE html><html>")
    assert not slack_api._looks_like_html(b"\x89PNG\r\n\x1a\n", {"content-type": "image/png"})


def test_quote_line_truncates_long_quotes():
    line = slack_api._quote_line("x" * 5000, author="alice", where="in #general")
    assert line.startswith("[quoted from alice in #general] ")
    assert len(line) <= slack_api._QUOTE_LIMIT + 40
    assert line.endswith("…")
    assert slack_api._quote_line("   ") == ""


def test_share_text_reads_attachments_and_quote_blocks():
    message = {
        "attachments": [
            {"is_share": True, "author_name": "bob", "channel_name": "dev", "text": "hello"},
            {"is_msg_unfurl": True, "fallback": "fallback quote"},
            {"text": "not a share, ignored"},
        ],
        "blocks": [
            {
                "elements": [
                    {"type": "rich_text_quote", "elements": [{"type": "text", "text": "quoted words"}]},
                    {"type": "rich_text", "elements": [{"type": "text", "text": "own text"}]},
                ]
            }
        ],
    }
    out = share_text(message)
    assert "[quoted from bob in #dev] hello" in out
    assert "[quoted] fallback quote" in out
    assert "[quoted] quoted words" in out
    assert "own text" not in out
    assert share_text({}) == ""


def test_message_text_combines_own_text_and_quotes():
    message = {
        "text": "explain this",
        "attachments": [{"is_share": True, "text": "the thing"}],
    }
    assert message_text(message) == "explain this\n\n[quoted] the thing"
    assert message_text({"text": "solo"}) == "solo"
    assert message_text({"attachments": [{"is_share": True, "text": "only quote"}]}) == "[quoted] only quote"


def test_attached_files_note_skips_images_and_audio_and_caps_list():
    event = {
        "files": [
            {"name": "pic.png", "mimetype": "image/png", "filetype": "png"},
            {"name": "voice.ogg", "mimetype": "audio/ogg", "filetype": "ogg"},
            {"name": "doc.pdf", "mimetype": "application/pdf", "filetype": "pdf", "id": "F1"},
            *[{"name": f"f{i}.zip", "mimetype": "application/zip"} for i in range(8)],
        ]
    }
    note = attached_files_note(event)
    assert note.startswith("[attached files: ")
    assert "doc.pdf (pdf, F1)" in note
    assert "pic.png" not in note
    assert "voice.ogg" not in note
    assert note.count(";") == 4  # five names total, doc.pdf plus four zips
    assert attached_files_note({"files": []}) == ""
    # nested message payload (app_unfurl style) is also read
    nested = {"message": {"files": [{"name": "a.txt", "mimetype": "text/plain"}]}}
    assert "a.txt" in attached_files_note(nested)


# ------------------------------------------------------------------ thin wrappers


def test_react_and_unreact_swallow_failures():
    async def boom(**kwargs):
        raise api_error("already_reacted")

    client = FakeClient(reactions_add=boom, reactions_remove=boom)
    run(react(client, "C1", "1.0", "eyes"))
    run(unreact(client, "C1", "1.0", "eyes"))
    assert client.names() == ["reactions_add", "reactions_remove"]


def test_user_info_and_label_fallbacks():
    client = FakeClient(users_info=lambda **kw: {"user": {"profile": {"display_name": "Al"}}})
    assert run(user_info(client, "U1")) == {"profile": {"display_name": "Al"}}
    assert run(user_label(client, "U1")) == "Al (<@U1>)"

    async def boom(**kw):
        raise api_error("user_not_found")

    failing = FakeClient(users_info=boom)
    assert run(user_info(failing, "U2")) is None
    assert run(user_label(failing, "U2")) == "<@U2>"


def test_channel_info_and_ensure_public_member_paths():
    member = FakeClient(
        conversations_info=lambda **kw: {"channel": {"id": "C1", "is_member": True}}
    )
    assert run(ensure_public_member(member, "C1")) == "member"

    private = FakeClient(
        conversations_info=lambda **kw: {"channel": {"id": "C1", "is_private": True}}
    )
    assert run(ensure_public_member(private, "C1")) == "private"

    async def join(**kw):
        return {"ok": True}

    joiner = FakeClient(
        conversations_info=lambda **kw: {"channel": {"id": "C1"}},
        conversations_join=join,
    )
    assert run(ensure_public_member(joiner, "C1")) == "joined"

    async def join_no_scope(**kw):
        raise api_error("missing_scope")

    no_scope = FakeClient(
        conversations_info=lambda **kw: {"channel": {"id": "C1"}},
        conversations_join=join_no_scope,
    )
    assert run(ensure_public_member(no_scope, "C1")) == "missing_scope"

    async def info_boom(**kw):
        raise api_error("channel_not_found")

    assert run(channel_info(FakeClient(conversations_info=info_boom), "C9")) is None
    assert run(ensure_public_member(FakeClient(conversations_info=info_boom), "C9")) == "failed"


def test_user_info_and_channel_info_are_ttl_cached():
    calls = {"n": 0}

    def users_info(**kw):
        calls["n"] += 1
        return {"user": {"id": kw["user"], "profile": {"display_name": "Al"}}}

    client = FakeClient(users_info=users_info)
    assert run(user_info(client, "U1"))["id"] == "U1"
    assert run(user_info(client, "U1"))["id"] == "U1"
    assert calls["n"] == 1  # second read served from the cache
    assert run(user_info(client, "U2"))["id"] == "U2"
    assert calls["n"] == 2

    ccalls = {"n": 0}

    def conversations_info(**kw):
        ccalls["n"] += 1
        return {"channel": {"id": kw["channel"], "name": "general"}}

    cclient = FakeClient(conversations_info=conversations_info)
    assert run(channel_info(cclient, "C1"))["name"] == "general"
    assert run(channel_info(cclient, "C1"))["name"] == "general"
    assert ccalls["n"] == 1

    # failures are never cached
    async def boom(**kw):
        raise api_error("user_not_found")

    failing = FakeClient(users_info=boom)
    assert run(user_info(failing, "U9")) is None
    assert run(user_info(failing, "U9")) is None
    assert failing.names().count("users_info") == 2

    # ensure_public_member must not trust a cached is_member
    seen = {"n": 0}

    def info(**kw):
        seen["n"] += 1
        return {"channel": {"id": "C1", "is_member": True}}

    member = FakeClient(conversations_info=info)
    assert run(ensure_public_member(member, "C1")) == "member"
    assert run(ensure_public_member(member, "C1")) == "member"
    assert seen["n"] == 2  # both checks went to the API

    # profile-change hook drops the raw info cache too
    run(user_info(client, "U1"))
    clear_display_cache("U1")
    run(user_info(client, "U1"))
    assert calls["n"] == 3


def test_usergroup_member_helpers():
    client = FakeClient(
        usergroups_users_list=lambda **kw: {"users": ["U1", "U2"]},
        usergroups_users_update=lambda **kw: {"ok": True},
    )
    assert run(usergroup_members(client, "S1")) == ["U1", "U2"]
    assert run(ensure_usergroup_member(client, "S1", "U1")) == "already"
    assert run(ensure_usergroup_member(client, "S1", "U3")) == "added"
    update = [c for c in client.calls if c[0] == "usergroups_users_update"][0]
    assert update[1]["users"] == "U1,U2,U3"
    assert run(ensure_usergroup_not_member(client, "S1", "U9")) == "not_member"
    assert run(ensure_usergroup_not_member(client, "S1", "U1")) == "removed"

    # refusing to empty a group
    solo = FakeClient(
        usergroups_users_list=lambda **kw: {"users": ["U1"]},
        usergroups_users_update=lambda **kw: {"ok": True},
    )
    assert run(ensure_usergroup_not_member(solo, "S1", "U1")) == "failed"

    async def boom(**kw):
        raise api_error("not_found")

    broken = FakeClient(usergroups_users_list=boom)
    assert run(usergroup_members(broken, "S1")) is None
    assert run(ensure_usergroup_member(broken, "S1", "U1")) == "failed"


def test_is_channel_member_paginates_and_handles_errors():
    pages = iter([
        {"members": ["U1"], "response_metadata": {"next_cursor": "c2"}},
        {"members": ["U2"], "response_metadata": {"next_cursor": ""}},
    ])
    client = FakeClient(conversations_members=lambda **kw: next(pages))
    assert run(is_channel_member(client, "C1", "U2")) is True
    assert len(client.calls) == 2

    one = FakeClient(conversations_members=lambda **kw: {"members": ["U1"]})
    assert run(is_channel_member(one, "C1", "U9")) is False

    async def boom(**kw):
        raise api_error("channel_not_found")

    assert run(is_channel_member(FakeClient(conversations_members=boom), "C1", "U1")) is None


def test_invite_to_channel_treats_already_in_channel_as_success():
    ok = FakeClient(conversations_invite=lambda **kw: {"ok": True})
    assert run(invite_to_channel(ok, "C1", "U1")) == (True, None)

    async def already(**kw):
        raise api_error("already_in_channel")

    assert run(invite_to_channel(FakeClient(conversations_invite=already), "C1", "U1")) == (True, None)

    async def nope(**kw):
        raise api_error("cant_invite")

    assert run(invite_to_channel(FakeClient(conversations_invite=nope), "C1", "U1")) == (False, "cant_invite")


def test_granted_scopes_parses_header_and_caches():
    class Resp:
        headers = {"x-oauth-scopes": "chat:write, reactions:write"}

    slack_api._scope_cache.clear()
    client = FakeClient(token="xoxb-scopes", auth_test=lambda **kw: Resp())
    scopes = run(granted_scopes(client))
    assert scopes == {"chat:write", "reactions:write"}
    # second call served from cache (no new auth_test call)
    assert run(granted_scopes(client)) == scopes
    assert client.names().count("auth_test") == 1
    assert run(granted_scopes(None)) is None

    async def boom(**kw):
        raise api_error("invalid_auth")

    assert run(granted_scopes(FakeClient(token="xoxb-broken", auth_test=boom))) is None


def test_app_manage_url_resolves_and_falls_back():
    assert run(app_manage_url(None)) == "https://api.slack.com/apps"
    slack_api._app_id_cache.clear()
    client = FakeClient(
        token="xoxb-app",
        auth_test=lambda **kw: {"bot_id": "B1"},
        bots_info=lambda **kw: {"bot": {"app_id": "A123"}},
    )
    assert run(app_manage_url(client)) == "https://api.slack.com/apps/A123"

    async def boom(**kw):
        raise api_error("invalid_auth")

    assert run(app_manage_url(FakeClient(token="xoxb-broken2", auth_test=boom))) == "https://api.slack.com/apps"


def test_user_display_caches_and_clear_display_cache():
    clear_display_cache()
    client = FakeClient(
        users_info=lambda **kw: {
            "user": {
                "real_name": "Alice",
                "profile": {"display_name": "Al", "image_72": "https://img/72.png"},
            }
        }
    )
    display = run(user_display(client, "U1"))
    assert display == {"username": "Al", "icon_url": "https://img/72.png"}
    assert run(user_display(client, "U1")) == display
    assert client.names().count("users_info") == 1  # cached
    clear_display_cache("U1")
    run(user_display(client, "U1"))
    assert client.names().count("users_info") == 2
    assert run(user_display(client, "")) == {}

    async def boom(**kw):
        raise api_error("user_not_found")

    assert run(user_display(FakeClient(users_info=boom), "U9")) == {}


def test_ttl_caches_are_swept_past_the_cap():
    import time as _time

    from bot import slack_api

    slack_api._display_cache.clear()
    slack_api._scope_cache.clear()
    slack_api._app_id_cache.clear()
    slack_api._users_cache.clear()
    now = _time.monotonic()
    # fill past the cap with expired entries
    for i in range(slack_api._CACHE_MAX + 50):
        slack_api._display_cache[f"u{i}"] = (now - 10_000, {"username": "x"})
        slack_api._users_cache[i] = (now - 10_000, [])
    for i in range(slack_api._CACHE_MAX + 50):
        slack_api._scope_cache[f"s{i}"] = (now - 10_000, set())
        slack_api._app_id_cache[f"a{i}"] = "x"
    slack_api._sweep_caches(now)
    assert len(slack_api._display_cache) == 0
    assert len(slack_api._users_cache) == 0
    assert len(slack_api._scope_cache) == 0
    assert len(slack_api._app_id_cache) == 0
    # fresh entries survive
    slack_api._display_cache["fresh"] = (now, {"username": "x"})
    slack_api._sweep_caches(now)
    assert "fresh" in slack_api._display_cache


def test_mcp_sessions_are_capped():
    from bot.ai import mcp

    mcp._sessions.clear()
    for i in range(mcp._SESSIONS_MAX + 20):
        mcp._remember_session(f"https://mcp{i}.example", f"s{i}")
    assert len(mcp._sessions) <= mcp._SESSIONS_MAX
    mcp._sessions.clear()


class _CappedStreamResp:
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


class _CappedHttp:
    def __init__(self, resp):
        self._resp = resp

    def stream(self, method, url, **kwargs):
        return self._resp


def test_fetch_json_capped_parses_small_body():
    import json as _json

    body = _json.dumps({"a": 1}).encode()
    resp = _CappedStreamResp(200, [body], {"content-length": str(len(body))})
    status, data = asyncio.run(
        slack_api.fetch_json_capped(_CappedHttp(resp), "https://x.test")
    )
    assert status == 200
    assert data == {"a": 1}


def test_fetch_json_capped_rejects_non_200_and_oversize_and_bad_json():
    import json as _json  # noqa: F401

    status, data = asyncio.run(
        slack_api.fetch_json_capped(_CappedHttp(_CappedStreamResp(500, [b"x"])), "https://x.test")
    )
    assert (status, data) == (500, None)

    status, data = asyncio.run(
        slack_api.fetch_json_capped(
            _CappedHttp(_CappedStreamResp(200, [b"x"], {"content-length": "2000000"})),
            "https://x.test",
        )
    )
    assert (status, data) == (200, None)

    chunk = b"a" * 600_000
    status, data = asyncio.run(
        slack_api.fetch_json_capped(
            _CappedHttp(_CappedStreamResp(200, [chunk, chunk])), "https://x.test"
        )
    )
    assert (status, data) == (200, None)

    status, data = asyncio.run(
        slack_api.fetch_json_capped(
            _CappedHttp(_CappedStreamResp(200, [b"{nope"])), "https://x.test"
        )
    )
    assert (status, data) == (200, None)
