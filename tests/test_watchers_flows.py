import asyncio
import email
import json
from email.message import EmailMessage
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

from bot.db import Database
from bot.features import watchers
from bot.runtime import runtime


def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "watcher_flows.db"))
    db.init()
    return db


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "owner_user_id": "U_OWNER",
        "github_watch": False,
        "github_watch_interval": 300,
        "watch_github_notifications": False,
        "watch_github_notifications_interval": 600,
        "watch_email": False,
        "watch_email_interval": 900,
        "watch_email_limit": 5,
        "watch_urls": (),
        "watch_url_interval": 300,
        "watch_url_timeout": 10,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


class FakeHttp:
    response: ClassVar[FakeResponse] = FakeResponse(payload=[])
    requests: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        FakeHttp.requests.append((url, kwargs))
        if isinstance(FakeHttp.response, Exception):
            raise FakeHttp.response
        return FakeHttp.response


def test_github_notifications_baselines_then_reports_new_items(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_github_notifications", "true")
        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        monkeypatch.setattr(watchers, "_github_repo", lambda: ("token", "org/repo"))
        monkeypatch.setattr(watchers.httpx, "AsyncClient", FakeHttp)
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        FakeHttp.response = FakeResponse(
            payload=[
                {
                    "id": "n1",
                    "repository": {"full_name": "org/repo", "html_url": "https://github/1"},
                    "subject": {"title": "review requested"},
                    "reason": "review_requested",
                }
            ]
        )
        asyncio.run(watchers._github_notifications())
        assert notify.await_count == 0
        assert watchers._seen(watchers.NOTIFY_SEEN_KEY) == {"n1"}

        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        FakeHttp.response = FakeResponse(
            payload=[
                {
                    "id": "n2",
                    "repository": {"full_name": "org/repo", "html_url": "https://github/2"},
                    "subject": {"title": "build failed"},
                    "reason": "ci_activity",
                }
            ]
        )
        asyncio.run(watchers._github_notifications())
        assert notify.await_count == 1
        assert "new github notifications" in notify.await_args.args[0]
        assert "build failed" in notify.await_args.args[0]
        assert "n2" in watchers._seen(watchers.NOTIFY_SEEN_KEY)
    finally:
        runtime.db, runtime.settings = old


def test_github_notifications_skips_disabled_and_bad_responses(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        asyncio.run(watchers._github_notifications())

        db.kv_set("config:watch_github_notifications", "true")
        monkeypatch.setattr(watchers, "_github_repo", lambda: ("", ""))
        asyncio.run(watchers._github_notifications())

        monkeypatch.setattr(watchers, "_github_repo", lambda: ("token", "org/repo"))
        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        FakeHttp.response = FakeResponse(status=500)
        asyncio.run(watchers._github_notifications())

        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        FakeHttp.response = RuntimeError("offline")
        asyncio.run(watchers._github_notifications())
    finally:
        runtime.db, runtime.settings = old


def test_email_watcher_baselines_then_reports_new_mail(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_email", "true")
        monkeypatch.setattr(watchers, "_last_email", -1e9)
        monkeypatch.setattr(
            watchers.integrations,
            "imap_config",
            lambda *_args: {"host": "imap.example", "user": "u", "password": "p", "port": "993"},
        )
        fetch = lambda *_args: (
            ["1"],
            [{"uid": "1", "subject": "deploy", "from": "CI", "snippet": "red"}],
        )
        monkeypatch.setattr(watchers, "_fetch_unseen", fetch)
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        asyncio.run(watchers._email())
        assert notify.await_count == 0
        assert watchers._seen(watchers.EMAIL_SEEN_KEY) == {"1"}

        monkeypatch.setattr(watchers, "_last_email", -1e9)
        monkeypatch.setattr(
            watchers,
            "_fetch_unseen",
            lambda *_args: (
                ["1", "2"],
                [{"uid": "2", "subject": "deploy", "from": "CI", "snippet": "red"}],
            ),
        )
        asyncio.run(watchers._email())
        assert notify.await_count == 1
        assert "new email" in notify.await_args.args[0]
        assert "deploy" in notify.await_args.args[0]
        assert "2" in watchers._seen(watchers.EMAIL_SEEN_KEY)
    finally:
        runtime.db, runtime.settings = old


def test_email_watcher_skips_unconfigured_and_handles_failures(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        monkeypatch.setattr(watchers, "_last_email", -1e9)
        asyncio.run(watchers._email())

        db.kv_set("config:watch_email", "true")
        monkeypatch.setattr(
            watchers.integrations,
            "imap_config",
            lambda *_args: {"host": "", "user": "", "password": "", "port": ""},
        )
        asyncio.run(watchers._email())

        monkeypatch.setattr(
            watchers.integrations,
            "imap_config",
            lambda *_args: {"host": "imap", "user": "u", "password": "p", "port": "bad"},
        )
        monkeypatch.setattr(
            watchers,
            "_fetch_unseen",
            lambda *_args: (_ for _ in ()).throw(RuntimeError("offline")),
        )
        asyncio.run(watchers._email())
    finally:
        runtime.db, runtime.settings = old


def test_email_watcher_falls_back_when_fetched_messages_are_missing(
    tmp_path, monkeypatch
):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_email", "true")
        db.kv_set(watchers.EMAIL_SEEN_KEY, json.dumps(["0"]))
        monkeypatch.setattr(watchers, "_last_email", -1e9)
        monkeypatch.setattr(
            watchers.integrations,
            "imap_config",
            lambda *_args: {"host": "imap", "user": "u", "password": "p", "port": "993"},
        )
        monkeypatch.setattr(
            watchers,
            "_fetch_unseen",
            lambda *_args: (["1", "2", "3"], []),
        )
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        asyncio.run(watchers._email())
        assert "3 new unread email(s)" in notify.await_args.args[0]
    finally:
        runtime.db, runtime.settings = old


def test_urls_watcher_records_baseline_and_reports_changes(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_urls", "https://a.example,https://b.example")
        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        up = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_url_up", up)
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        asyncio.run(watchers._urls())
        assert notify.await_count == 0
        state = json.loads(db.kv_get(watchers.URL_STATE_KEY))
        assert state == {"https://a.example": True, "https://b.example": True}

        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        up.side_effect = [False, True]
        asyncio.run(watchers._urls())
        assert notify.await_count == 1
        assert "*down*" in notify.await_args.args[0]
        state = json.loads(db.kv_get(watchers.URL_STATE_KEY))
        assert state["https://a.example"] is False

        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        up.side_effect = [True, True]
        asyncio.run(watchers._urls())
        assert notify.await_count == 2
        assert "*back up*" in notify.await_args.args[0]
    finally:
        runtime.db, runtime.settings = old


def test_urls_watcher_ignores_invalid_urls_and_corrupt_state(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_urls", "ftp://bad.example,https://good.example")
        db.kv_set(watchers.URL_STATE_KEY, "not json")
        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        up = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_url_up", up)
        asyncio.run(watchers._urls())
        assert up.await_args.args[0] == "https://good.example"
        state = json.loads(db.kv_get(watchers.URL_STATE_KEY))
        assert state == {"https://good.example": True}

        # No configured URLs is a no-op.
        db.kv_set("config:watch_urls", "")
        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        up.reset_mock()
        asyncio.run(watchers._urls())
        assert up.await_count == 0
    finally:
        runtime.db, runtime.settings = old


def _message_bytes(subject="hello", body="world"):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = "Sender <sender@example.com>"
    message.set_content(body)
    return message.as_bytes()


def test_fetch_unseen_reads_mail_and_always_logs_out(monkeypatch):
    class FakeIMAP:
        instances: ClassVar[list] = []

        def __init__(self, host, port, timeout):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.logged_out = False
            FakeIMAP.instances.append(self)

        def login(self, user, password):
            return "OK", [b""]

        def select(self, mailbox, readonly=False):
            assert mailbox == "INBOX"
            assert readonly is True
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"2 1"]
            assert command == "fetch"
            uid = args[0]
            return "OK", [(b"1 (RFC822)", _message_bytes(subject=f"mail {uid}"))]

        def logout(self):
            self.logged_out = True
            return "BYE", [b""]

    monkeypatch.setattr(watchers.imaplib, "IMAP4_SSL", FakeIMAP)
    uids, messages = watchers._fetch_unseen("imap.example", 993, "u", "p", 5)
    assert uids == ["2", "1"]
    assert [message["uid"] for message in messages] == ["1", "2"]
    assert messages[0]["subject"] == "mail 1"
    assert "sender@example.com" in messages[0]["from"]
    assert messages[0]["snippet"] == "world"
    assert FakeIMAP.instances[0].logged_out is True


def test_fetch_unseen_raises_on_login_select_and_search_errors(monkeypatch):
    class BaseIMAP:
        def __init__(self, *args, **kwargs):
            self.logged_out = False

        def login(self, user, password):
            return "OK", [b""]

        def select(self, mailbox, readonly=False):
            return "OK", [b"1"]

        def uid(self, command, *args):
            return "OK", [b""]

        def logout(self):
            self.logged_out = True

    class LoginFail(BaseIMAP):
        def login(self, user, password):
            return "NO", [b""]

    class SelectFail(BaseIMAP):
        def select(self, mailbox, readonly=False):
            return "NO", [b""]

    class SearchFail(BaseIMAP):
        def uid(self, command, *args):
            return "NO", [b""]

    for cls in (LoginFail, SelectFail, SearchFail):
        monkeypatch.setattr(watchers.imaplib, "IMAP4_SSL", cls)
        try:
            watchers._fetch_unseen("imap.example", 993, "u", "p", 5)
            assert False, cls.__name__
        except RuntimeError:
            pass


def test_fetch_unseen_skips_unusable_fetches_and_logout_errors(monkeypatch):
    class FakeIMAP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, user, password):
            return "OK", [b""]

        def select(self, mailbox, readonly=False):
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"1"]
            return "OK", [b"not a tuple"]

        def logout(self):
            raise RuntimeError("logout failed")

    monkeypatch.setattr(watchers.imaplib, "IMAP4_SSL", FakeIMAP)
    uids, messages = watchers._fetch_unseen("imap.example", 993, "u", "p", 5)
    assert uids == ["1"]
    assert messages == []


def test_url_watcher_prunes_state_for_removed_urls(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings(
        watch_urls=("https://a.example", "https://b.example")
    )
    try:
        # stale entry for a url that is no longer configured
        db.kv_set(
            watchers.URL_STATE_KEY,
            json.dumps(
                {
                    "https://a.example": True,
                    "https://gone.example": False,
                }
            ),
        )
        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        monkeypatch.setattr(watchers, "_url_up", AsyncMock(return_value=True))
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)

        asyncio.run(watchers._urls())

        state = json.loads(db.kv_get(watchers.URL_STATE_KEY) or "{}")
        assert "https://gone.example" not in state
        assert state == {"https://a.example": True, "https://b.example": True}
        # a.example stayed up, so no notification; b.example is new (baseline)
        assert notify.await_count == 0

        # now a.example goes down -> one down notification, state updated
        monkeypatch.setattr(watchers, "_last_urls", -1e9)
        async def flaky(url, timeout):
            return url != "https://a.example"
        monkeypatch.setattr(watchers, "_url_up", flaky)
        asyncio.run(watchers._urls())
        assert notify.await_count == 1
        assert ":warning:" in notify.await_args.args[0]
        state = json.loads(db.kv_get(watchers.URL_STATE_KEY) or "{}")
        assert state["https://a.example"] is False
    finally:
        runtime.db, runtime.settings = old


def test_github_notification_escapes_mentions_and_links_in_subject(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = (runtime.db, runtime.settings)
    runtime.db, runtime.settings = db, _settings()
    try:
        db.kv_set("config:watch_github_notifications", "true")
        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        monkeypatch.setattr(watchers, "_github_repo", lambda: ("token", "org/repo"))
        monkeypatch.setattr(watchers.httpx, "AsyncClient", FakeHttp)
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr(watchers, "_notify", notify)
        FakeHttp.response = FakeResponse(payload=[])  # baseline the seen set
        asyncio.run(watchers._github_notifications())
        assert notify.await_count == 0
        monkeypatch.setattr(watchers, "_last_notifications", -1e9)
        FakeHttp.response = FakeResponse(
            payload=[
                {
                    "id": "evil1",
                    "repository": {"full_name": "org/repo", "html_url": "https://github/1"},
                    "subject": {"title": "<@U999> <https://evil.example|pwn> *hi*"},
                    "reason": "mention",
                }
            ]
        )
        asyncio.run(watchers._github_notifications())
        text = notify.await_args.args[0]
        # mention/link/bold syntax from the feed must be escaped, not live
        assert "<@U999>" not in text
        assert "&lt;@U999&gt;" in text
        assert "<https://evil.example|pwn>" not in text
        assert "&lt;https://evil.example|pwn&gt;" in text
    finally:
        runtime.db, runtime.settings = old


def test_fetch_message_skips_body_of_oversized_mail(monkeypatch):
    calls: list[tuple] = []

    class FakeIMAP:
        def uid(self, command, *args):
            calls.append((command, args))
            if args and args[-1] == "(RFC822.SIZE)":
                return "OK", [b"1 (UID 1 RFC822.SIZE 99999999)"]
            if args and args[-1] == "(BODY.PEEK[HEADER])":
                msg = email.message_from_bytes(
                    b"Subject: huge mail\r\nFrom: big@example.com\r\n\r\n"
                )
                return "OK", [(b"1 (BODY[HEADER])", msg.as_bytes())]
            return "OK", [(b"1 (RFC822)", b"Subject: small\r\n\r\nbody")]

    client = FakeIMAP()
    msg = watchers._fetch_message(client, "1")
    assert msg is not None
    assert msg["Subject"] == "huge mail"
    assert calls[-1][1][-1] == "(BODY.PEEK[HEADER])"

    # a small message still gets the full RFC822 fetch
    class SmallIMAP:
        def uid(self, command, *args):
            if args and args[-1] == "(RFC822.SIZE)":
                return "OK", [b"1 (UID 2 RFC822.SIZE 1234)"]
            return "OK", [(b"2 (RFC822)", b"Subject: small\r\n\r\nbody")]

    msg = watchers._fetch_message(SmallIMAP(), "2")
    assert msg is not None
    assert msg["Subject"] == "small"


def test_decode_header_survives_an_unknown_charset():
    # a raw RFC 2047 encoded word with a bogus charset: decoding the chunk
    # with it would raise LookupError, the fallback must not
    raw = "=?x-nonsense-codec?b?c3ViamVjdA==?="
    out = watchers._decode_header(raw)
    assert out == "subject"


def test_email_snippet_survives_an_unknown_part_charset():
    msg = email.message_from_bytes(
        b"Content-Type: text/plain; charset=x-nonsense-codec\r\n\r\nhello body"
    )
    assert watchers._email_snippet(msg) == "hello body"
