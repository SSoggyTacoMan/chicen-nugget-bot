"""Pinned downloads for links that come from users, models or other sites."""

from __future__ import annotations

import asyncio
import socket

import httpx
import pytest

from bot import slack_api
from bot.slack_api import BlockedHostError, PinnedTransport, public_http


class FakeStream:
    def __init__(self, peer: str | None) -> None:
        self.peer = peer

    def get_extra_info(self, name: str):
        if name == "server_addr" and self.peer is not None:
            return (self.peer, 443)
        return None


class FakeInner(httpx.AsyncBaseTransport):
    """Records what the pinned transport sends and answers from a script."""

    def __init__(self, answers=None, peer: str | None = "use-target") -> None:
        self.answers = answers or {}
        self.peer = peer
        self.seen: list[tuple[str, str, dict]] = []
        self.closed_responses = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(
            (str(request.url), request.headers.get("host", ""), dict(request.extensions))
        )
        status, headers, body = self.answers.get(request.url.path, (200, {}, b"ok"))
        peer = request.url.host if self.peer == "use-target" else self.peer
        extensions = {} if peer == "none" else {"network_stream": FakeStream(peer)}
        inner = self

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield body

            async def aclose(self) -> None:
                inner.closed_responses += 1

        return httpx.Response(
            status, headers=headers, stream=Body(), extensions=extensions, request=request
        )


def _dns(monkeypatch, table: dict[str, list[str]]) -> None:
    def fake_getaddrinfo(host, *_args, **_kwargs):
        if host not in table:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in table[host]]

    monkeypatch.setattr(slack_api.socket, "getaddrinfo", fake_getaddrinfo)


def _get(transport: PinnedTransport, url: str) -> httpx.Response:
    async def run():
        return await transport.handle_async_request(httpx.Request("GET", url))

    return asyncio.run(run())


def test_request_goes_to_the_checked_address_with_the_real_hostname(monkeypatch):
    _dns(monkeypatch, {"pics.example": ["93.184.216.34"]})
    inner = FakeInner()
    response = _get(PinnedTransport(inner), "https://pics.example:8443/cat.png?x=1")
    assert response.status_code == 200
    sent_url, host_header, extensions = inner.seen[0]
    assert sent_url == "https://93.184.216.34:8443/cat.png?x=1"
    assert host_header == "pics.example:8443"
    assert extensions["sni_hostname"] == "pics.example"
    # httpx resolves relative redirects against this, so the name comes back.
    assert str(response.request.url) == "https://pics.example:8443/cat.png?x=1"


def test_plain_http_gets_no_tls_name(monkeypatch):
    _dns(monkeypatch, {"pics.example": ["93.184.216.34"]})
    inner = FakeInner()
    _get(PinnedTransport(inner), "http://pics.example/cat.png")
    assert "sni_hostname" not in inner.seen[0][2]


def test_ipv6_answer_is_pinned_in_brackets(monkeypatch):
    def fake_getaddrinfo(host, *_args, **_kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", 0, 0, 0))]

    monkeypatch.setattr(slack_api.socket, "getaddrinfo", fake_getaddrinfo)
    inner = FakeInner()
    _get(PinnedTransport(inner), "https://v6.example/x")
    assert inner.seen[0][0] == "https://[2606:4700:4700::1111]/x"


@pytest.mark.parametrize(
    "answers",
    [["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["93.184.216.34", "192.168.1.2"]],
)
def test_private_or_mixed_answers_are_refused_before_connecting(monkeypatch, answers):
    _dns(monkeypatch, {"sneaky.example": answers})
    inner = FakeInner()
    with pytest.raises(BlockedHostError):
        _get(PinnedTransport(inner), "https://sneaky.example/a.png")
    assert inner.seen == []


def test_private_literal_and_unknown_host_are_refused(monkeypatch):
    _dns(monkeypatch, {})
    inner = FakeInner()
    for url in ("http://127.0.0.1/", "http://[::1]/", "https://nowhere.example/"):
        with pytest.raises(BlockedHostError):
            _get(PinnedTransport(inner), url)
    assert inner.seen == []


def test_a_different_peer_is_refused_and_closed(monkeypatch):
    _dns(monkeypatch, {"pics.example": ["93.184.216.34"]})
    inner = FakeInner(peer="10.0.0.9")
    with pytest.raises(BlockedHostError):
        _get(PinnedTransport(inner), "https://pics.example/cat.png")
    assert inner.closed_responses == 1


def test_an_unreadable_peer_fails_closed(monkeypatch):
    _dns(monkeypatch, {"pics.example": ["93.184.216.34"]})
    inner = FakeInner(peer="none")
    with pytest.raises(BlockedHostError):
        _get(PinnedTransport(inner), "https://pics.example/cat.png")


def test_redirects_are_checked_again_on_every_hop(monkeypatch):
    _dns(
        monkeypatch,
        {
            "pics.example": ["93.184.216.34"],
            "cdn.example": ["151.101.1.1"],
            "inside.example": ["10.1.2.3"],
        },
    )
    inner = FakeInner(
        answers={
            "/start": (302, {"location": "/moved"}, b""),
            "/moved": (302, {"location": "https://cdn.example/real.png"}, b""),
            "/real.png": (200, {}, b"png"),
            "/evil": (302, {"location": "http://inside.example/admin"}, b""),
        }
    )

    async def run(url: str) -> httpx.Response:
        async with public_http(
            transport=PinnedTransport(inner), follow_redirects=True
        ) as http:
            return await http.get(url)

    response = asyncio.run(run("https://pics.example/start"))
    assert response.status_code == 200
    assert [s[0] for s in inner.seen] == [
        "https://93.184.216.34/start",
        "https://93.184.216.34/moved",
        "https://151.101.1.1/real.png",
    ]
    assert [s[1] for s in inner.seen] == ["pics.example", "pics.example", "cdn.example"]

    inner.seen.clear()
    with pytest.raises((BlockedHostError, ValueError)):
        asyncio.run(run("https://pics.example/evil"))
    assert all("10.1.2.3" not in s[0] for s in inner.seen)


def test_public_http_ignores_proxies_and_takes_only_a_pinned_transport():
    client = public_http(timeout=5)
    assert client._trust_env is False
    assert isinstance(client._transport, PinnedTransport)
    asyncio.run(client.aclose())
    with pytest.raises(TypeError):
        public_http(transport=httpx.AsyncHTTPTransport())


def test_non_http_scheme_is_refused():
    inner = FakeInner()
    with pytest.raises(BlockedHostError):
        _get(PinnedTransport(inner), "ftp://pics.example/cat.png")
    assert inner.seen == []
