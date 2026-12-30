"""Small async wrappers around the Slack Web API with consistent error handling."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import httpx
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from bot.utils.text import MAX_SLACK_TEXT, chunk_text, escape_mrkdwn

logger = logging.getLogger(__name__)


def _blocked_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for anything that is not a globally routable address.

    ``is_global`` covers RFC1918, loopback, link-local (including the cloud
    metadata address), reserved and multicast space, plus shared/CGNAT
    (100.64.0.0/10) on modern Python versions.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global


async def is_private_host(hostname: str) -> bool:
    if not hostname:
        return True
    try:
        ip = ipaddress.ip_address(hostname)
        return _blocked_address(ip)
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, hostname, None)
    except OSError:
        return True
    if not infos:
        return True
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if _blocked_address(ip):
            return True
    return False


_SLACK_FILE_HOSTS = (".slack.com", ".slack-edge.com", ".slack-files.com")


def is_slack_file_url(url: str) -> bool:
    """True for https URLs on Slack's own file hosts (safe to send a Slack token to)."""
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    return any(host == suffix[1:] or host.endswith(suffix) for suffix in _SLACK_FILE_HOSTS)


def _sniff_image_mime(data: bytes) -> str | None:
    """Return the image type of ``data`` from its magic bytes, or None.

    Slack redirects an unauthorized file download to the workspace login page
    with a 200, so trusting the declared mimetype sends HTML to the model.
    """
    if len(data) < 12:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _looks_like_html(content: bytes, headers: Mapping[str, str] | None = None) -> bool:
    """True when a download actually returned an HTML page (e.g. a login redirect)."""
    ctype = str((headers or {}).get("content-type", "")).lower()
    if "text/html" in ctype:
        return True
    head = content.lstrip()[:64].lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html") or head.startswith(b"<")


def _slack_file_auth(token: str | None, cookie: str | None) -> list[dict[str, str]]:
    """Auth header sets to try for a private file, in order.

    A bot token can download files in its own workspace, but files that live in
    another workspace of an Enterprise Grid answer it with a login redirect.
    The signed-in web session cookie still works there, and the two must be
    sent separately: a request carrying both is redirected as well.
    """
    attempts: list[dict[str, str]] = []
    if token:
        attempts.append({"Authorization": f"Bearer {token}"})
    if cookie:
        attempts.append({"Cookie": f"d={cookie}"})
    return attempts


async def _download_capped(
    http: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
) -> tuple[int, bytes | None, Mapping[str, str]]:
    """GET a url, stopping as soon as the body passes ``max_bytes``.

    Returns (status, body, headers); body is None on a non-200 or when too large.
    """
    kwargs: dict[str, Any] = {}
    if headers:
        kwargs["headers"] = headers
    if params:
        kwargs["params"] = params
    async with http.stream("GET", url, **kwargs) as resp:
        if resp.status_code != 200:
            return resp.status_code, None, resp.headers
        declared = resp.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            return resp.status_code, None, resp.headers
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return resp.status_code, None, resp.headers
        return resp.status_code, bytes(buf), resp.headers


async def fetch_json_capped(
    http: httpx.AsyncClient,
    url: str,
    max_bytes: int = 1_000_000,
    *,
    params: Mapping[str, Any] | None = None,
) -> tuple[int, Any]:
    """GET a JSON document without ever buffering more than max_bytes.

    Returns (status, parsed-json-or-None); None on non-200, oversized body
    or invalid JSON.
    """
    status, body, _headers = await _download_capped(http, url, max_bytes, params=params)
    if status != 200 or body is None:
        return status, None
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


async def slack_host_filter(request: httpx.Request) -> None:
    """Request hook: refuse any hop (including redirects) that leaves Slack's hosts."""
    if not is_slack_file_url(str(request.url)):
        raise ValueError(f"blocked non-slack host for an authenticated download: {request.url.host}")


async def ssrf_filter(request: httpx.Request) -> None:
    host = request.url.host
    if not host or await is_private_host(host):
        raise ValueError(f"blocked request to private or loopback host: {host}")


class BlockedHostError(httpx.TransportError):
    """A request was refused because its host isn't a public address."""


async def public_address(host: str) -> str:
    """Resolve ``host`` once and return an address only if every answer is public."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _blocked_address(literal):
            raise BlockedHostError(f"blocked request to private or loopback host: {host}")
        return str(literal)
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError as exc:
        raise BlockedHostError(f"couldn't look up host: {host}") from exc
    addresses: list[str] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _blocked_address(ip):
            raise BlockedHostError(f"blocked request to private or loopback host: {host}")
        addresses.append(str(ip))
    if not addresses:
        raise BlockedHostError(f"couldn't look up host: {host}")
    return addresses[0]


class PinnedTransport(httpx.AsyncBaseTransport):
    """Send every request, redirects included, only to a checked public address.

    The host is resolved once per request and the connection goes to that exact
    address, so a second DNS answer (DNS rebinding) can't swap in a private one
    between the check and the connection. The Host header and TLS name stay the
    original hostname, and the socket's real peer is checked before the
    response is handed back.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        # trust_env=False: no proxy from the environment may carry the
        # request somewhere other than the checked address.
        self._inner = inner or httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        original = request.url
        host = original.host
        if original.scheme not in {"http", "https"} or not host:
            raise BlockedHostError(f"blocked non-http request: {original}", request=request)
        address = await public_address(host)
        if original.scheme == "https":
            request.extensions = {**request.extensions, "sni_hostname": host}
        request.url = original.copy_with(host=address)
        try:
            response = await self._inner.handle_async_request(request)
        finally:
            # Redirects are resolved against response.request.url, so the
            # hostname has to come back before httpx sees the response.
            request.url = original
        try:
            _check_peer(response, address)
        except BlockedHostError:
            await response.aclose()
            raise
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def _check_peer(response: httpx.Response, expected: str) -> None:
    """Refuse a response unless its socket peer is exactly ``expected``.

    Fails closed when the peer can't be read.
    """
    stream = response.extensions.get("network_stream")
    if stream is None:
        raise BlockedHostError("couldn't confirm where the request connected")
    try:
        peer = stream.get_extra_info("server_addr")
        peer_ip = ipaddress.ip_address(peer[0])
    except Exception:  # noqa: BLE001
        raise BlockedHostError("couldn't confirm where the request connected") from None
    if _blocked_address(peer_ip) or peer_ip != ipaddress.ip_address(expected):
        raise BlockedHostError("the request connected to a private address")


def public_http(**kwargs: Any) -> httpx.AsyncClient:
    """An httpx client for links that come from users, models or other sites.

    Every hop is pinned to a checked public address (see PinnedTransport). The
    old request hook stays as a second check.
    """
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    hooks["request"] = [ssrf_filter, *hooks.get("request", [])]
    transport = kwargs.pop("transport", None) or PinnedTransport()
    if not isinstance(transport, PinnedTransport):
        raise TypeError("public_http only takes a PinnedTransport")
    # a caller that forgets a timeout must not hang the event loop forever
    kwargs.setdefault("timeout", 30)
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        event_hooks=hooks,
        **kwargs,
    )



def error_code(exc: Exception) -> str:
    if isinstance(exc, SlackApiError):
        try:
            return exc.response.get("error") or str(exc)
        except Exception:  # noqa: BLE001
            return str(exc)
    return str(exc)


async def post(
    client: AsyncWebClient,
    channel: str,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
    thread_ts: str | None = None,
    unfurl_links: bool = False,
    username: str | None = None,
    icon_url: str | None = None,
    notification_text: str | None = None,
) -> dict[str, Any] | None:
    """Post a message.

    ``username`` and ``icon_url`` use Slack's ``chat:write.customize`` scope:
    the message is still a bot message with the app badge, but it displays the
    supplied name and avatar instead of the app's own.

    ``notification_text`` keeps the real body in blocks and sends a generic
    fallback as ``text``. Slack uses ``text`` for push notifications, the
    conversation list and accessibility, so secret chats don't leak their
    content into previews.
    """
    # Without blocks, `text` is the whole message and Slack rejects it past
    # ~4000 chars, so split oversized plain-text posts into numbered parts.
    # (Block-based posts keep their per-block 3000-char budget instead.)
    if blocks is None and len(text or "") > MAX_SLACK_TEXT:
        # leave room for the "(n/m)\n" label so a chunk never re-triggers splitting
        chunks = chunk_text(text, MAX_SLACK_TEXT - 16)
        last: dict[str, Any] | None = None
        for index, chunk in enumerate(chunks):
            label = chunk if len(chunks) == 1 else f"({index + 1}/{len(chunks)})\n{chunk}"
            last = await post(
                client,
                channel,
                label,
                blocks=None,
                thread_ts=thread_ts,
                unfurl_links=unfurl_links,
                username=username,
                icon_url=icon_url,
                notification_text=notification_text if index == 0 else None,
            )
        return last

    extra: dict[str, Any] = {}
    if username:
        extra["username"] = username
    if icon_url:
        extra["icon_url"] = icon_url
    if notification_text:
        if not blocks:
            # block section text caps at 3000 chars, so split the body into
            # per-block sections instead of one oversized block
            blocks = [
                {"type": "section", "text": {"type": "mrkdwn", "text": part}}
                for part in (chunk_text(text, 2900) or [text])
            ]
        text = notification_text
    try:
        response = await client.chat_postMessage(
            channel=channel,
            text=text,
            blocks=blocks,
            thread_ts=thread_ts,
            unfurl_links=unfurl_links,
            unfurl_media=unfurl_links,
            **extra,
        )
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            return dict(data)
        return data if data else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("chat_postMessage failed for %s: %s", channel, error_code(exc))
        return None


async def update(
    client: AsyncWebClient,
    channel: str,
    ts: str,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
) -> bool:
    if blocks is not None and len(text or "") > MAX_SLACK_TEXT:
        # blocks carry the real content; text is only the fallback/preview,
        # so clamping it beats failing the whole update past ~4000 chars
        text = text[: MAX_SLACK_TEXT - 1] + "…"
    try:
        await client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("chat_update failed for %s/%s: %s", channel, ts, error_code(exc))
        return False


async def post_ephemeral(
    client: AsyncWebClient,
    channel: str,
    user: str,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
    thread_ts: str | None = None,
) -> bool:
    # Ephemeral text allows more than a normal post, but a long list (e.g. 200
    # snippets) still overflows it, so split oversized plain-text ephemerals too.
    if blocks is None and len(text or "") > MAX_SLACK_TEXT:
        chunks = chunk_text(text, MAX_SLACK_TEXT - 16)
        ok = True
        for index, chunk in enumerate(chunks):
            label = chunk if len(chunks) == 1 else f"({index + 1}/{len(chunks)})\n{chunk}"
            ok = await post_ephemeral(client, channel, user, label, thread_ts=thread_ts) and ok
        return ok
    try:
        await client.chat_postEphemeral(
            channel=channel, user=user, text=text, blocks=blocks, thread_ts=thread_ts
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.info("chat_postEphemeral failed for %s, falling back to DM: %s", user, error_code(exc))
        return bool(await post(client, user, text, blocks=blocks))


async def react(client: AsyncWebClient, channel: str, ts: str, emoji: str) -> None:
    try:
        await client.reactions_add(channel=channel, timestamp=ts, name=emoji)
    except Exception:  # noqa: BLE001 - reactions are a nicety
        pass


async def unreact(client: AsyncWebClient, channel: str, ts: str, emoji: str) -> None:
    try:
        await client.reactions_remove(channel=channel, timestamp=ts, name=emoji)
    except Exception:  # noqa: BLE001
        pass


async def user_info(client: AsyncWebClient, user_id: str) -> dict[str, Any] | None:
    # profiles change rarely; a short TTL cache keeps per-turn label lookups
    # off the API. Failures are never cached.
    key = (_client_cache_key(client), "user", user_id)
    now = time.monotonic()
    _sweep_caches(now)
    cached = _info_cache.get(key)
    if cached and now - cached[0] < _INFO_TTL:
        return cached[1]
    try:
        response = await client.users_info(user=user_id)
        user = response.get("user")
    except Exception as exc:  # noqa: BLE001
        logger.info("users_info failed for %s: %s", user_id, error_code(exc))
        return None
    if isinstance(user, dict):
        _info_cache[key] = (now, user)
    return user


async def user_label(client: AsyncWebClient, user_id: str) -> str:
    user = await user_info(client, user_id)
    if not user:
        return f"<@{user_id}>"
    profile = user.get("profile") or {}
    name = profile.get("display_name") or user.get("real_name") or user.get("name") or user_id
    # the profile name is external text; escape it in case the label lands in mrkdwn
    return f"{escape_mrkdwn(str(name))} (<@{user_id}>)"


_display_cache: dict[str, tuple[float, dict[str, str]]] = {}
_info_cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_INFO_TTL = 300.0
_CACHE_MAX = 1024


def _client_cache_key(client: Any) -> str:
    token = getattr(client, "token", "")
    return token if isinstance(token, str) and token else str(id(client))


def _sweep_caches(now: float) -> None:
    """Drop expired entries from the TTL caches once they grow past a cap."""
    for cache, ttl in (
        (_display_cache, _DISPLAY_TTL),
        (_scope_cache, _TOKEN_INFO_TTL),
        (_app_id_cache, None),
        (_users_cache, _USERS_CACHE_TTL),
        (_info_cache, _INFO_TTL),
    ):
        if len(cache) <= _CACHE_MAX:
            continue
        for key, value in list(cache.items()):
            stamp = value[0] if isinstance(value, tuple) else None
            if ttl is None or stamp is None or now - stamp >= ttl:
                cache.pop(key, None)


_DISPLAY_TTL = 600.0
_scope_cache: dict[str, tuple[float, set[str]]] = {}
_app_id_cache: dict[str, str] = {}
_TOKEN_INFO_TTL = 60.0


def clear_display_cache(user_id: str | None = None) -> None:
    """Forget cached names after a profile change."""
    if user_id:
        _display_cache.pop(user_id, None)
        for key in [k for k in _info_cache if k[1] == "user" and k[2] == user_id]:
            _info_cache.pop(key, None)
    else:
        _display_cache.clear()
        _info_cache.clear()


async def granted_scopes(client: AsyncWebClient | None) -> set[str] | None:
    """Scopes actually granted to a token, or None if the check failed.

    Slack silently ignores ``username``/``icon_url`` when the app lacks
    ``chat:write.customize``. Checking the headers lets us fail honestly instead
    of claiming a message went out under the owner's name when it didn't.
    """
    if client is None:
        return None
    key = getattr(client, "token", "") or str(id(client))
    now = time.monotonic()
    _sweep_caches(now)
    cached = _scope_cache.get(key)
    if cached and now - cached[0] < _TOKEN_INFO_TTL:
        return cached[1]
    try:
        response = await client.auth_test()
        headers = getattr(response, "headers", None)
        if not isinstance(headers, Mapping):
            return None
        raw = headers.get("x-oauth-scopes", "")
    except Exception as exc:  # noqa: BLE001
        logger.info("auth_test failed while checking scopes: %s", error_code(exc))
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    scopes = {item.strip() for item in raw.split(",") if item.strip()}
    _scope_cache[key] = (now, scopes)
    return scopes


async def app_manage_url(client: AsyncWebClient | None) -> str:
    """Best-effort link to the app's settings page for a reinstall."""
    if client is None:
        return "https://api.slack.com/apps"
    key = getattr(client, "token", "") or str(id(client))
    if key in _app_id_cache:
        return _app_id_cache[key]
    try:
        auth = await client.auth_test()
        bot_id = auth.get("bot_id")
        if bot_id:
            info = await client.bots_info(bot=bot_id)
            app_id = ((info.get("bot") or {}).get("app_id")) or ""
            if app_id:
                url = f"https://api.slack.com/apps/{app_id}"
                _app_id_cache[key] = url
                return url
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not resolve app id: %s", error_code(exc))
    return "https://api.slack.com/apps"


async def user_display(client: AsyncWebClient, user_id: str) -> dict[str, str]:
    """Name + avatar suitable for ``chat:write.customize``.

    Cached for ten minutes so owner-name posting does not call ``users.info``
    on every message. Returns an empty dict when the profile cannot be read.
    """
    if not user_id:
        return {}
    now = time.monotonic()
    _sweep_caches(now)
    cached = _display_cache.get(user_id)
    if cached and (now - cached[0]) < _DISPLAY_TTL:
        return cached[1]
    user = await user_info(client, user_id)
    if not user:
        return {}
    profile = user.get("profile") or {}
    name = (
        profile.get("display_name")
        or user.get("real_name")
        or profile.get("real_name")
        or user.get("name")
        or ""
    ).strip()
    icon = (
        profile.get("image_192")
        or profile.get("image_132")
        or profile.get("image_72")
        or ""
    )
    display: dict[str, str] = {}
    if name:
        display["username"] = name
    if icon:
        display["icon_url"] = icon
    if display:
        _display_cache[user_id] = (now, display)
    return display


async def channel_info(
    client: AsyncWebClient, channel_id: str, *, use_cache: bool = True
) -> dict[str, Any] | None:
    # cached like user_info; ensure_public_member passes use_cache=False because
    # is_member must be fresh right before a join decision.
    key = (_client_cache_key(client), "channel", channel_id)
    now = time.monotonic()
    if use_cache:
        _sweep_caches(now)
        cached = _info_cache.get(key)
        if cached and now - cached[0] < _INFO_TTL:
            return cached[1]
    try:
        response = await client.conversations_info(channel=channel_id)
        channel = response.get("channel")
    except Exception as exc:  # noqa: BLE001
        logger.info("conversations_info failed for %s: %s", channel_id, error_code(exc))
        return None
    if use_cache and isinstance(channel, dict):
        _info_cache[key] = (now, channel)
    return channel


async def ensure_public_member(client: AsyncWebClient, channel_id: str) -> str:
    """Join a public channel if needed. Returns member/joined/private/failed/missing_scope."""
    info = await channel_info(client, channel_id, use_cache=False)
    if not info:
        return "failed"
    if info.get("is_member"):
        return "member"
    if info.get("is_private") or info.get("is_archived"):
        return "private"
    try:
        await client.conversations_join(channel=channel_id)
        return "joined"
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        if code == "missing_scope":
            return "missing_scope"
        logger.warning("conversations_join failed for %s: %s", channel_id, code)
        return "failed"


async def all_channels(client: AsyncWebClient) -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    cursor = None
    for attempt in range(4):
        try:
            while True:
                response = await client.conversations_list(
                    types="public_channel,private_channel",
                    exclude_archived=True,
                    limit=200,
                    cursor=cursor,
                )
                channels.extend(response.get("channels") or [])
                cursor = (response.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    return channels
        except Exception as exc:  # noqa: BLE001
            if error_code(exc) == "ratelimited" and attempt < 3:
                await asyncio.sleep(attempt + 1)
                continue
            logger.warning("conversations_list failed: %s", error_code(exc))
            break
    return channels


_users_cache: dict[str | int, tuple[float, list[dict[str, Any]]]] = {}
_USERS_CACHE_TTL = 600.0


async def all_users(client: AsyncWebClient) -> list[dict[str, Any]]:
    tok = getattr(client, "token", None)
    cache_key: str | int = tok if isinstance(tok, str) and tok else id(client)
    now = time.monotonic()
    _sweep_caches(now)
    cached = _users_cache.get(cache_key)
    if cached and (now - cached[0]) < _USERS_CACHE_TTL:
        return cached[1]

    users: list[dict[str, Any]] = []
    cursor = None
    for attempt in range(4):
        try:
            while True:
                response = await client.users_list(limit=200, cursor=cursor)
                users.extend(response.get("members") or [])
                cursor = (response.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
            _users_cache[cache_key] = (now, users)
            return users
        except Exception as exc:  # noqa: BLE001
            if error_code(exc) == "ratelimited" and attempt < 3:
                await asyncio.sleep(attempt + 1)
                continue
            logger.info("users_list failed: %s", error_code(exc))
            if cached:
                return cached[1]
            return users
    return users


# usergroup membership updates are read-modify-write over the full member
# list; serialize them so two quick button clicks can't drop one another.
_USERGROUP_LOCK = asyncio.Lock()


async def all_usergroups(
    client: AsyncWebClient, *, include_disabled: bool = False
) -> list[dict[str, Any]] | None:
    """List workspace user groups (ping groups), or None when it fails."""
    try:
        response = await client.usergroups_list(
            include_disabled=include_disabled, include_count=True
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("usergroups_list failed: %s", error_code(exc))
        return None
    groups = response.get("usergroups") if hasattr(response, "get") else None
    if not isinstance(groups, list):
        return []
    return [group for group in groups if isinstance(group, dict)]


async def _edge_post(url: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    async with httpx.AsyncClient(timeout=15) as http:
        response = await http.post(url, json=body, headers=headers)
        return response.json()


async def web_usergroups(
    client: AsyncWebClient, query: str, *, include_disabled: bool = False
) -> list[dict[str, Any]]:
    """Look up ping groups the way Slack's web client does.

    A browser session (xoxc) token on Enterprise Grid gets ``ok`` with no groups
    from ``usergroups.list``, so ask the web client's lookup service instead.
    Returns [] for other token types or when the lookup fails.
    """
    token = getattr(client, "token", None)
    if not isinstance(token, str) or not token.startswith("xoxc"):
        return []
    try:
        auth = await client.auth_test()
        scope = auth.get("enterprise_id") or auth.get("team_id")
        if re.fullmatch(r"s0[a-z0-9]{5,}", query, re.IGNORECASE):
            query = query.upper()
        if re.fullmatch(r"S[A-Z0-9]{6,}", query):
            endpoint, body = "info", {"ids": [query]}
        else:
            endpoint, body = "search", {"query": query, "count": 30}
        data = await _edge_post(
            f"https://edgeapi.slack.com/cache/{scope}/usergroups/{endpoint}",
            {"token": token, **body},
            dict(client.headers),
        )
        if not data.get("ok"):
            logger.warning("usergroup web lookup failed: %s", data.get("error"))
            return []
        return [
            group
            for group in data.get("results") or []
            if isinstance(group, dict)
            and (include_disabled or not group.get("date_delete"))
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("usergroup web lookup failed: %s", type(exc).__name__)
        return []


async def usergroup_members(client: AsyncWebClient, group_id: str) -> list[str] | None:
    try:
        response = await client.usergroups_users_list(usergroup=group_id)
        return list(response.get("users") or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("usergroups_users_list failed: %s", error_code(exc))
        return None


async def ensure_usergroup_member(client: AsyncWebClient, group_id: str, user_id: str) -> str:
    async with _USERGROUP_LOCK:
        members = await usergroup_members(client, group_id)
        if members is None:
            return "failed"
        if user_id in members:
            return "already"
        try:
            await client.usergroups_users_update(
                usergroup=group_id, users=",".join(members + [user_id])
            )
            return "added"
        except Exception as exc:  # noqa: BLE001
            logger.warning("usergroups_users_update failed: %s", error_code(exc))
            return "failed"


async def ensure_usergroup_not_member(client: AsyncWebClient, group_id: str, user_id: str) -> str:
    async with _USERGROUP_LOCK:
        members = await usergroup_members(client, group_id)
        if members is None:
            return "failed"
        if user_id not in members:
            return "not_member"
        remaining = [member for member in members if member != user_id]
        if not remaining:
            logger.warning("refusing to empty usergroup %s", group_id)
            return "failed"
        try:
            await client.usergroups_users_update(
                usergroup=group_id, users=",".join(remaining)
            )
            return "removed"
        except Exception as exc:  # noqa: BLE001
            logger.warning("usergroups_users_update failed: %s", error_code(exc))
            return "failed"


async def toggle_usergroup_member(
    client: AsyncWebClient, group_id: str, user_id: str
) -> str:
    """Add or remove one user from a usergroup under the shared lock."""
    async with _USERGROUP_LOCK:
        members = await usergroup_members(client, group_id)
        if members is None:
            return "failed"
        if user_id in members:
            remaining = [member for member in members if member != user_id]
            if not remaining:
                logger.warning("refusing to empty usergroup %s", group_id)
                return "failed_empty"
            try:
                await client.usergroups_users_update(
                    usergroup=group_id, users=",".join(remaining)
                )
                return "removed"
            except Exception as exc:  # noqa: BLE001
                logger.warning("usergroups_users_update failed: %s", error_code(exc))
                return "failed_remove"
        try:
            await client.usergroups_users_update(
                usergroup=group_id, users=",".join(members + [user_id])
            )
            return "added"
        except Exception as exc:  # noqa: BLE001
            logger.warning("usergroups_users_update failed: %s", error_code(exc))
            return "failed_add"


async def is_channel_member(
    client: AsyncWebClient, channel_id: str, user_id: str
) -> bool | None:
    """True/False, or None when membership can't be checked."""
    cursor = None
    try:
        while True:
            response = await client.conversations_members(
                channel=channel_id, limit=1000, cursor=cursor
            )
            if user_id in (response.get("members") or []):
                return True
            cursor = (response.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return False
    except Exception as exc:  # noqa: BLE001
        logger.info("conversations_members failed for %s: %s", channel_id, error_code(exc))
        return None


async def invite_to_channel(
    client: AsyncWebClient, channel_id: str, user_id: str
) -> tuple[bool, str | None]:
    """Returns (ok, error). `already_in_channel` counts as success."""
    try:
        await client.conversations_invite(channel=channel_id, users=user_id)
        return True, None
    except Exception as exc:  # noqa: BLE001
        code = error_code(exc)
        if code == "already_in_channel":
            return True, None
        logger.warning("conversations_invite failed for %s in %s: %s", user_id, channel_id, code)
        return False, code


_QUOTE_LIMIT = 600


def _rich_text(element: Any) -> str:
    """Flatten one Slack rich text element into plain text."""
    if not isinstance(element, Mapping):
        return ""
    kind = element.get("type")
    if kind == "text":
        return str(element.get("text") or "")
    if kind == "user":
        return f"<@{element.get('user_id')}>"
    if kind == "channel":
        return f"<#{element.get('channel_id')}>"
    if kind == "link":
        return str(element.get("url") or "")
    if kind == "emoji":
        return f":{element.get('name')}:"
    pieces: list[str] = []
    for value in element.values():
        if isinstance(value, list):
            pieces.extend(_rich_text(item) for item in value)
    return "".join(piece for piece in pieces if piece)


def _quote_line(raw: str, *, author: str = "", where: str = "") -> str:
    text = " ".join((raw or "").split())
    if not text:
        return ""
    if len(text) > _QUOTE_LIMIT:
        text = text[: _QUOTE_LIMIT - 1].rstrip() + "…"
    source = " ".join(part for part in (author, where) if part)
    return f"[quoted from {source}] {text}" if source else f"[quoted] {text}"


def share_text(message: Mapping[str, Any]) -> str:
    """Quoted content of a Slack message, which often isn't in ``text``.

    Sharing a message or thread into a channel puts the original in
    ``attachments`` (``is_share`` / ``is_msg_unfurl``), and the quote action
    uses a ``rich_text_quote`` block. Reading only ``text`` leaves a message
    like "explain why this is stupid" with nothing to explain, so the model
    answers whatever it saw before instead.
    """
    quotes: list[str] = []
    for attachment in message.get("attachments") or []:
        if not isinstance(attachment, Mapping):
            continue
        if not (
            attachment.get("is_share")
            or attachment.get("is_msg_unfurl")
            or attachment.get("is_reply_unfurl")
        ):
            continue
        author = str(attachment.get("author_name") or "").strip()
        channel_name = str(attachment.get("channel_name") or "").strip()
        body = attachment.get("text") or attachment.get("fallback") or ""
        line = _quote_line(
            str(body),
            author=author,
            where=f"in #{channel_name}" if channel_name else "",
        )
        if line:
            quotes.append(line)

    for block in message.get("blocks") or []:
        if not isinstance(block, Mapping):
            continue
        for element in block.get("elements") or []:
            if not isinstance(element, Mapping):
                continue
            if element.get("type") != "rich_text_quote":
                continue
            line = _quote_line(_rich_text(element))
            if line:
                quotes.append(line)
    return "\n".join(quotes)


def message_text(message: Mapping[str, Any]) -> str:
    """A message's own text plus any quoted or shared content."""
    text = str(message.get("text") or "").strip()
    quote = share_text(message)
    if not quote:
        return text
    return f"{text}\n\n{quote}".strip() if text else quote


def attached_files_note(event: Mapping[str, Any]) -> str:
    """One line naming files the model can't see inline (PDFs, docs, zips).

    Images are sent as pixels and voice clips as transcripts. Anything else
    used to vanish, so a message that was only a PDF got no reply at all.
    """
    files = event.get("files") or []
    if not files and isinstance(event.get("message"), Mapping):
        files = event["message"].get("files") or []
    names: list[str] = []
    for f in files:
        if not isinstance(f, Mapping):
            continue
        mime = str(f.get("mimetype") or "")
        if mime.startswith("image/") and "svg" not in mime:
            continue
        if _is_audio_file(dict(f)):
            continue
        name = str(f.get("name") or f.get("title") or "file").strip()
        kind = str(f.get("filetype") or mime or "file").strip()
        fid = str(f.get("id") or "").strip()
        names.append(f"{name} ({kind}{', ' + fid if fid else ''})")
    if not names:
        return ""
    return "[attached files: " + "; ".join(names[:5]) + "]"


async def fetch_slack_images(
    event: dict[str, Any], token: str, max_images: int = 3, cookie: str | None = None
) -> list[str]:
    files = event.get("files") or []
    if not files and isinstance(event.get("message"), dict):
        files = event["message"].get("files") or []

    images = [
        f
        for f in files
        if isinstance(f, dict)
        and str(f.get("mimetype", "")).startswith("image/")
        and "svg" not in str(f.get("mimetype", ""))
    ][:max_images]

    data_urls: list[str] = []
    attempts = _slack_file_auth(token, cookie)
    if images and attempts:
        async with httpx.AsyncClient(
            timeout=20, follow_redirects=True, event_hooks={"request": [slack_host_filter]}
        ) as http:
            for f in images:
                url = f.get("url_private_download") or f.get("url_private")
                size = f.get("size", 0)
                if not url or not is_slack_file_url(url) or (size and size > 15 * 1024 * 1024):
                    continue
                for headers in attempts:
                    try:
                        status, content, _ = await _download_capped(
                            http, url, 15 * 1024 * 1024, headers=headers
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("exception fetching slack image %s: %s", url, exc)
                        continue
                    if status != 200 or not content:
                        logger.warning("failed to fetch slack image %s: HTTP %s", url, status)
                        continue
                    mimetype = _sniff_image_mime(content)
                    if mimetype is None:
                        logger.warning(
                            "slack file %s is not a decodable image (%s bytes)",
                            url,
                            len(content),
                        )
                        continue
                    b64 = base64.b64encode(content).decode("ascii")
                    data_urls.append(f"data:{mimetype};base64,{b64}")
                    break

    if not data_urls:
        text = event.get("text") or ""
        if not text and isinstance(event.get("message"), dict):
            text = event["message"].get("text") or ""
        img_pattern = r'https?://[^\s<>\"\'\)\|]+\.(?:png|jpg|jpeg|webp|gif)(?:\?[^\s<>\"\'\)\|]*)?'
        found_urls = re.findall(img_pattern, text, re.IGNORECASE)[:max_images]
        if found_urls:
            async with public_http(timeout=10, follow_redirects=True) as http:
                for img_url in found_urls:
                    parsed = urlparse(img_url)
                    host = (parsed.hostname or "").lower()
                    if not host or await is_private_host(host):
                        continue
                    try:
                        status, content, resp_headers = await _download_capped(
                            http, img_url, 10 * 1024 * 1024
                        )
                        if status == 200 and content:
                            ctype = resp_headers.get("content-type", "").split(";")[0].strip()
                            if not ctype.startswith("image/"):
                                ext = parsed.path.rsplit(".", 1)[-1].lower()
                                ctype = f"image/{ext}" if ext in {"png", "jpg", "jpeg", "webp", "gif"} else "image/png"
                                if ctype == "image/jpg":
                                    ctype = "image/jpeg"
                            b64 = base64.b64encode(content).decode("ascii")
                            data_urls.append(f"data:{ctype};base64,{b64}")
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("exception fetching image url %s: %s", img_url, exc)

    return data_urls


_AUDIO_EXTS = {"mp3", "m4a", "wav", "ogg", "oga", "opus", "webm", "flac", "aac"}


def _is_audio_file(f: dict[str, Any]) -> bool:
    mime = str(f.get("mimetype") or "").lower()
    ftype = str(f.get("filetype") or "").lower()
    subtype = str(f.get("subtype") or "").lower()
    if mime.startswith("audio/") or subtype in {"slack_audio", "voice_message", "audio"}:
        return True
    if f.get("audio_wave_samples") is not None:
        return True
    if ftype in _AUDIO_EXTS and not mime.startswith("video/"):
        return True
    return ftype == "webm" and mime in {"video/webm", "audio/webm", ""} and bool(f.get("duration_ms"))


def _slack_file_transcript(f: dict[str, Any]) -> str:
    tr = f.get("transcription")
    if not isinstance(tr, dict):
        return ""
    if tr.get("text"):
        return str(tr["text"]).strip()
    preview = tr.get("preview")
    if isinstance(preview, dict) and preview.get("content"):
        return str(preview["content"]).strip()
    return ""


def _record_transcription_cost(
    model: str, event: dict[str, Any], usage: dict[str, Any]
) -> None:
    """Attribute the provider's reported transcription cost to the sender."""
    details = usage.get("cost_details") or {}
    try:
        cost = float(details.get("upstream_inference_cost") or usage.get("cost") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    if cost <= 0:
        return
    from bot.runtime import runtime

    if runtime.budget is None:
        return
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    user_id = str(event.get("user") or message.get("user") or "")
    runtime.budget.record(
        kind="transcription",
        model=model,
        user_id=user_id,
        cost_usd=cost,
    )


async def transcribe_slack_audio(
    event: dict[str, Any],
    token: str,
    settings: Any,
    cookie: str | None = None,
    max_clips: int = 2,
) -> list[str]:
    """Extract or transcribe Slack voice messages and audio clips."""
    files = event.get("files") or []
    if not files and isinstance(event.get("message"), dict):
        files = event["message"].get("files") or []

    clips = [f for f in files if isinstance(f, dict) and _is_audio_file(f)][:max_clips]
    if not clips:
        return []

    attempts = _slack_file_auth(token, cookie)

    api_key = getattr(settings, "ai_api_key", None)
    base_url = str(getattr(settings, "ai_base_url", "") or "").rstrip("/")
    transcripts: list[str] = []

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as http:
        for f in clips:
            name = str(f.get("name") or f.get("title") or "voice-message.webm")
            existing = _slack_file_transcript(f)
            if existing:
                transcripts.append(existing)
                continue

            url = f.get("url_private_download") or f.get("url_private")
            size = f.get("size", 0)
            if not url or not attempts or not is_slack_file_url(url) or (size and size > 25 * 1024 * 1024):
                transcripts.append(f"[Voice message attached: {name}, could not download]")
                continue

            audio_bytes = None
            status = 0
            for headers in attempts:
                try:
                    # Separate client: the Slack token must never follow a redirect
                    # off Slack, and the web session cookie is only ever sent to
                    # Slack's own file hosts.
                    async with httpx.AsyncClient(
                        timeout=30,
                        follow_redirects=True,
                        event_hooks={"request": [slack_host_filter]},
                    ) as slack_http:
                        status, content, resp_headers = await _download_capped(
                            slack_http, url, 25 * 1024 * 1024, headers=headers
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("exception fetching slack audio %s: %s", url, exc)
                    continue
                if status == 200 and content and not _looks_like_html(content, resp_headers):
                    audio_bytes = content
                    break
                logger.warning("failed to fetch slack audio %s: HTTP %s", url, status)
            if not audio_bytes:
                transcripts.append(f"[Voice message attached: {name}, download failed]")
                continue

            if not api_key or not base_url:
                transcripts.append(f"[Voice message attached: {name}, AI transcription not configured]")
                continue

            mimetype = str(f.get("mimetype") or "audio/webm")
            ftype = str(f.get("filetype") or name.rsplit(".", 1)[-1] if "." in name else "webm").lower()
            if ftype == "oga":
                ftype = "ogg"
            ai_headers = {"Authorization": f"Bearer {api_key}"}

            text = ""
            # 1. Dedicated transcription endpoint. Hack Club AI does not expose
            # /audio/transcriptions, so skip the guaranteed 404 there.
            if "hackclub.com" not in base_url.lower():
                try:
                    tr_resp = await http.post(
                        f"{base_url}/audio/transcriptions",
                        headers=ai_headers,
                        files={"file": (name, audio_bytes, mimetype)},
                        data={"model": "whisper-1"},
                    )
                    if tr_resp.status_code == 200:
                        text = str(tr_resp.json().get("text") or "").strip()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("whisper transcription attempt failed: %s", exc)

            # 2. Fallback to multimodal chat/completions input_audio. GPT Audio
            # is the most accurate model on HCAI; Gemini is the cheaper backup.
            if not text:
                b64 = base64.b64encode(audio_bytes).decode("ascii")
                fmt = ftype if ftype in {"wav", "mp3", "ogg", "m4a", "webm", "flac", "aac"} else "mp3"
                candidates = [
                    getattr(settings, "transcribe_model", None),
                    getattr(settings, "transcribe_fallback_model", None),
                    "google/gemini-2.5-flash",
                    getattr(settings, "ai_model", None),
                ]
                models: list[str] = []
                for candidate in candidates:
                    if isinstance(candidate, str) and candidate.strip() and candidate not in models:
                        models.append(candidate.strip())
                for model_id in models:
                    try:
                        chat_resp = await http.post(
                            f"{base_url}/chat/completions",
                            headers=ai_headers,
                            json={
                                "model": model_id,
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": [
                                            {
                                                "type": "text",
                                                "text": "Transcribe this voice message verbatim. Output only the transcript text.",
                                            },
                                            {
                                                "type": "input_audio",
                                                "input_audio": {"data": b64, "format": fmt},
                                            },
                                        ],
                                    }
                                ],
                                "max_tokens": 800,
                            },
                        )
                        if chat_resp.status_code == 200:
                            data = chat_resp.json()
                            choices = data.get("choices") or []
                            if choices:
                                text = str(
                                    (choices[0].get("message") or {}).get("content")
                                    or ""
                                ).strip()
                                if text:
                                    _record_transcription_cost(
                                        model_id,
                                        event,
                                        data.get("usage") or {},
                                    )
                                    break
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("chat audio transcription fallback failed (%s): %s", model_id, exc)

            if text:
                transcripts.append(text)
            else:
                transcripts.append(f"[Voice message attached: {name}, transcription failed]")

    return transcripts
