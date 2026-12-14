"""Add custom workspace emoji through Boi's browser session.

Slack has no bot-token method for adding emoji: ``admin.emoji.add`` needs an
org-wide admin install, which a personal bot never gets. A regular member can
still add emoji from the web client, which calls the undocumented
``emoji.add`` with the signed-in session token (``xoxc``) and its ``d``
cookie. Boi is a full member signed in that way, so this module uploads as
Boi. That is the same route #emojibot uses.

Anyone may ask for an emoji. Every attempt is written to the ``emoji_uploads``
table with the person who asked, and posted to an optional log channel, so
"added by Boi" in Slack's emoji list can always be traced to a real person.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import re
import socket
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageSequence

# Pillow's own decompression-bomb guard, tuned below the 150M decoded-pixel
# budget: a crafted gif/webp can declare huge frame dimensions in a tiny file,
# and Pillow would otherwise allocate up to its ~179M-pixel default first.
Image.MAX_IMAGE_PIXELS = 40_000_000

from bot.slack_api import (
    _blocked_address,
    _download_capped,
    _slack_file_auth,
    _sniff_image_mime,
    is_slack_file_url,
    slack_host_filter,
)
from bot.utils.text import escape_mrkdwn, inline_code, redact_error

logger = logging.getLogger(__name__)

# Slack shows emoji at 128px at most and asks for files under 128KB.
EMOJI_SIZE = 128
MAX_EMOJI_BYTES = 128 * 1024
MAX_SOURCE_BYTES = 15 * 1024 * 1024
MAX_NAME_LENGTH = 100
MAX_RATE_LIMIT_RETRIES = 3
MAX_REDIRECTS = 5
MAX_RETRY_WAIT = 30.0
# Animated sources are decoded frame by frame. Bound the work so a small gif
# with many huge frames can't eat the bot's memory or CPU.
MAX_FRAMES = 300
MAX_DECODED_PIXELS = 150_000_000
# A still image is decoded in full before it is shrunk.
MAX_STATIC_PIXELS = 25_000_000
# At most this many images are decoded at once; each one can hold tens of MB.
MAX_CONCURRENT_PREPARES = 2
# Total time for a public download, DNS and redirects included.
DOWNLOAD_DEADLINE = 45.0
_PREPARE_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_PREPARES)

LOG_CHANNEL_KEY = "config:emoji_log_channel"
ENABLED_KEY = "config:emoji_upload"

_NAME_OK_RE = re.compile(r"^[a-z0-9_\-']+$")

# emoji.add error codes, in words people understand.
_ERRORS = {
    "error_name_taken": "there's already an emoji called `:{name}:`. pick another name.",
    "error_name_taken_i18n": "`:{name}:` is a standard emoji name. pick another name.",
    "error_bad_name_i18n": "slack won't take `{name}` as an emoji name.",
    "error_missing_name": "the emoji needs a name.",
    "error_bad_format": "slack couldn't read that image. try a png, jpg or gif.",
    "error_too_big": "the image is still too big for slack after shrinking it.",
    "resized_but_still_too_large": "the image is still too big for slack after shrinking it.",
    "too_many_frames": "that gif has too many frames for an emoji.",
    "no_image_uploaded": "no image reached slack.",
    "not_authed": "boi's slack login isn't working, so it can't add emoji right now.",
    "invalid_auth": "boi's slack login has expired, so it can't add emoji right now.",
    "missing_scope": "boi's slack account isn't allowed to add emoji.",
    "not_allowed": "boi's slack account isn't allowed to add emoji in this workspace.",
    "restricted_action": "boi's slack account isn't allowed to add emoji in this workspace.",
}


class EmojiUploadError(Exception):
    """A user-facing reason the emoji was not added.

    ``uncertain`` means the request may have reached Slack (it timed out after
    sending), so the emoji might exist after all.
    """

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    mime: str
    animated: bool
    width: int
    height: int


@dataclass(frozen=True)
class SessionCredentials:
    token: str
    cookie: str


def normalize_name(raw: str) -> str:
    """Turn ``:My Cool Emoji:`` into ``my-cool-emoji`` or raise."""
    name = str(raw or "").strip().strip(":").strip().lower()
    name = re.sub(r"\s+", "-", name)
    if not name:
        raise EmojiUploadError("the emoji needs a name, like `:party-nugget:`.")
    if len(name) > MAX_NAME_LENGTH:
        raise EmojiUploadError(f"emoji names can be at most {MAX_NAME_LENGTH} characters.")
    if not _NAME_OK_RE.match(name):
        raise EmojiUploadError(
            "emoji names can only use lowercase letters, numbers, `-`, `_` and `'`."
        )
    return name


def session_credentials(settings: Any) -> SessionCredentials | None:
    """Boi's web session (xoxc token + d cookie), or None when not configured."""
    candidates = (
        (getattr(settings, "slack_web_token", None), getattr(settings, "slack_web_cookie", None)),
        (getattr(settings, "slack_user_token", None), getattr(settings, "slack_user_cookie", None)),
    )
    fallback_cookie = getattr(settings, "slack_web_cookie", None) or getattr(
        settings, "slack_user_cookie", None
    )
    for token, cookie in candidates:
        token = str(token or "")
        cookie = str(cookie or fallback_cookie or "")
        if token.startswith("xoxc") and cookie:
            return SessionCredentials(token=token, cookie=cookie)
    return None


def enabled(db: Any) -> bool:
    """On unless the owner switched it off. A failed read counts as off."""
    if db is None:
        return False
    try:
        value = str(db.kv_get(ENABLED_KEY) or "").strip().lower()
    except Exception:  # noqa: BLE001
        logger.warning("couldn't read the emoji upload switch; treating it as off")
        return False
    return value not in {"off", "false", "0", "no", "disabled"}


def log_channel(db: Any) -> str:
    if db is None:
        return ""
    try:
        return str(db.kv_get(LOG_CHANNEL_KEY) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------------ image
def _fit(size: tuple[int, int], box: int) -> tuple[int, int]:
    width, height = size
    if width <= box and height <= box:
        return width, height
    scale = box / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _save_static(image: Image.Image, box: int) -> bytes:
    frame = image.convert("RGBA")
    frame = frame.resize(_fit(frame.size, box), Image.LANCZOS)
    out = io.BytesIO()
    frame.save(out, format="PNG", optimize=True)
    data = out.getvalue()
    if len(data) > MAX_EMOJI_BYTES:
        out = io.BytesIO()
        frame.quantize(colors=128, method=Image.Quantize.FASTOCTREE).save(
            out, format="PNG", optimize=True
        )
        data = out.getvalue()
    return data


def _save_animated(
    frames: Sequence[Image.Image], durations: Sequence[int], box: int, loop: int | None
) -> bytes:
    size = _fit(frames[0].size, box)
    resized = [frame.convert("RGBA").resize(size, Image.LANCZOS) for frame in frames]
    out = io.BytesIO()
    options: dict[str, Any] = {
        "format": "GIF",
        "save_all": True,
        "append_images": resized[1:],
        "duration": list(durations),
        "disposal": 2,
        "optimize": True,
    }
    if loop is not None:
        options["loop"] = loop
    resized[0].save(out, **options)
    return out.getvalue()


def source_label(url: str) -> str:
    """A link as it may be stored: no login, query string or fragment."""
    try:
        parsed = urlparse(str(url or ""))
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
    except ValueError:  # a non-numeric or out-of-range port
        return ""
    return f"{parsed.scheme}://{host}{parsed.path}" if parsed.scheme and host else ""


def prepare_image(raw: bytes) -> PreparedImage:
    """Shrink an image to emoji size, keeping gif/webp animation."""
    with _PREPARE_SLOTS:
        return _prepare_image(raw)


def _prepare_image(raw: bytes) -> PreparedImage:
    try:
        image = Image.open(io.BytesIO(raw))
        frame_count = int(getattr(image, "n_frames", 1) or 1)
        width, height = image.size
    except Exception as exc:
        raise EmojiUploadError("that file isn't an image slack can use.") from exc
    # Check the size from the header, before anything is decoded.
    if frame_count <= 1 and width * height > MAX_STATIC_PIXELS:
        raise EmojiUploadError("that image is too large to turn into an emoji. try a smaller one.")
    try:
        if frame_count <= 1:
            image.load()
            return _prepare_static(image)
        return _prepare_animated(image, frame_count)
    except EmojiUploadError:
        raise
    except Exception as exc:
        # Truncated or corrupt frames surface as OSError/ValueError mid-decode.
        raise EmojiUploadError("that image looks damaged, so it can't become an emoji.") from exc


def _prepare_static(image: Image.Image) -> PreparedImage:
    data = _save_static(image, EMOJI_SIZE)
    if len(data) > MAX_EMOJI_BYTES:
        data = _save_static(image, EMOJI_SIZE // 2)
    if len(data) > MAX_EMOJI_BYTES:
        raise EmojiUploadError("the image is too detailed to fit slack's 128KB emoji limit.")
    with Image.open(io.BytesIO(data)) as check:
        width, height = check.size
    return PreparedImage(data, "image/png", False, width, height)


def _prepare_animated(image: Image.Image, frame_count: int) -> PreparedImage:
    if frame_count > MAX_FRAMES:
        raise EmojiUploadError(f"that gif has {frame_count} frames; emoji can have at most {MAX_FRAMES}.")
    width, height = image.size
    if width * height * frame_count > MAX_DECODED_PIXELS:
        raise EmojiUploadError("that gif is too large to turn into an emoji. try a smaller one.")

    # Shrink each frame as it is decoded, so only emoji-sized frames are kept.
    frames: list[Image.Image] = []
    durations: list[int] = []
    default_duration = int(image.info.get("duration") or 100)
    target = _fit(image.size, EMOJI_SIZE)
    decoded = 0
    for frame in ImageSequence.Iterator(image):
        # A gif's canvas can grow on later frames, so count each frame's real
        # size before converting it, not just the first frame's.
        decoded += frame.width * frame.height
        if decoded > MAX_DECODED_PIXELS:
            raise EmojiUploadError("that gif is too large to turn into an emoji. try a smaller one.")
        frames.append(frame.convert("RGBA").resize(target, Image.LANCZOS))
        durations.append(int(frame.info.get("duration") or default_duration) or 100)
    # No loop entry means the source plays once; keep it that way.
    loop = image.info.get("loop")
    loop = None if loop is None else int(loop)

    # Try smaller sizes, then drop every other frame (keeping the same speed)
    # until the gif fits.
    box = EMOJI_SIZE
    while True:
        data = _save_animated(frames, durations, box, loop)
        if len(data) <= MAX_EMOJI_BYTES:
            break
        if box > 64:
            box = 64
            continue
        if len(frames) <= 2:
            raise EmojiUploadError("that gif is too big to fit slack's 128KB emoji limit.")
        kept_frames = frames[::2]
        kept_durations = [
            sum(durations[index : index + 2]) for index in range(0, len(durations), 2)
        ]
        frames, durations = kept_frames, kept_durations
        box = EMOJI_SIZE
    with Image.open(io.BytesIO(data)) as check:
        width, height = check.size
        # Frames that resize to identical pixels get merged by the encoder.
        animated = int(getattr(check, "n_frames", 1) or 1) > 1
    return PreparedImage(data, "image/gif", animated, width, height)


# ------------------------------------------------------------------ source
def _image_files(message: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    if not isinstance(message, Mapping):
        return []
    files = message.get("files") or []
    return [
        f
        for f in files
        if isinstance(f, Mapping)
        and str(f.get("mimetype") or "").startswith("image/")
        and "svg" not in str(f.get("mimetype") or "")
    ]


async def _message_at(
    client: Any, channel: str, ts: str, thread_ts: str | None
) -> Mapping[str, Any] | None:
    if client is None or not channel or not ts:
        return None
    try:
        result = await client.conversations_history(
            channel=channel, latest=ts, oldest=ts, inclusive=True, limit=1
        )
        for message in result.get("messages") or []:
            if message.get("ts") == ts:
                return message
    except Exception as exc:  # noqa: BLE001
        logger.debug("history lookup for %s failed: %s", ts, exc)
    if thread_ts:
        try:
            result = await client.conversations_replies(
                channel=channel, ts=thread_ts, latest=ts, oldest=ts, inclusive=True, limit=2
            )
            for message in result.get("messages") or []:
                if message.get("ts") == ts:
                    return message
        except Exception as exc:  # noqa: BLE001
            logger.debug("replies lookup for %s failed: %s", ts, exc)
    return None


async def find_source_files(
    clients: Sequence[Any],
    channel: str | None,
    message_ts: str | None,
    thread_ts: str | None,
) -> list[Mapping[str, Any]]:
    """Image files on the triggering message, else on the thread's parent."""
    if not channel:
        return []
    targets = [ts for ts in (message_ts, thread_ts) if ts]
    seen: set[str] = set()
    for ts in targets:
        if ts in seen:
            continue
        seen.add(ts)
        for client in clients:
            message = await _message_at(client, channel, ts, thread_ts if ts != thread_ts else None)
            if message is None:
                continue
            files = _image_files(message)
            if files:
                return files
            break
    return []


async def download_slack_file(
    file: Mapping[str, Any], bot_token: str, cookie: str | None
) -> bytes:
    url = str(file.get("url_private_download") or file.get("url_private") or "")
    if not url or not is_slack_file_url(url):
        raise EmojiUploadError("couldn't find a downloadable image on that message.")
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, event_hooks={"request": [slack_host_filter]}
    ) as http:
        for headers in _slack_file_auth(bot_token, cookie):
            try:
                status, content, _ = await _download_capped(
                    http, url, MAX_SOURCE_BYTES, headers=headers
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("emoji source download failed: %s", redact_error(str(exc), 160))
                continue
            if status == 200 and content and _sniff_image_mime(content):
                return content
    raise EmojiUploadError("couldn't download that image from slack.")


async def _public_address(host: str) -> str:
    """Resolve ``host`` once and return an address only if every answer is public.

    The request is then sent to that exact address, so a second DNS lookup
    (DNS rebinding) can't swap in a private one between the check and the
    connection.
    """
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _blocked_address(literal):
            raise EmojiUploadError("that link points at a private address.")
        return str(literal)
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError as exc:
        raise EmojiUploadError("couldn't look up that link's host.") from exc
    addresses: list[str] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _blocked_address(ip):
            raise EmojiUploadError("that link points at a private address.")
        addresses.append(str(ip))
    if not addresses:
        raise EmojiUploadError("couldn't look up that link's host.")
    return addresses[0]


def _check_peer(resp: httpx.Response, expected: str) -> None:
    """Refuse a response unless its socket peer is exactly ``expected``.

    The request already targets the checked address literally; this reads the
    connection's real peer before any redirect is followed or body is read,
    and fails closed when the peer can't be read.
    """
    unconfirmed = "couldn't confirm where that link connected."
    stream = resp.extensions.get("network_stream")
    if stream is None:
        raise EmojiUploadError(unconfirmed)
    try:
        peer = stream.get_extra_info("server_addr")
        peer_ip = ipaddress.ip_address(peer[0])
    except Exception:  # noqa: BLE001
        raise EmojiUploadError(unconfirmed) from None
    if _blocked_address(peer_ip) or peer_ip != ipaddress.ip_address(expected):
        raise EmojiUploadError("that link points at a private address.")


async def download_url(url: str) -> bytes:
    """Fetch a public image within DOWNLOAD_DEADLINE seconds in total."""
    try:
        return await asyncio.wait_for(_download_url(url), DOWNLOAD_DEADLINE)
    except asyncio.TimeoutError as exc:
        raise EmojiUploadError("that link took too long to download.") from exc


async def _download_url(url: str) -> bytes:
    """Fetch a public image, pinning every hop to an address that was checked."""
    current = str(url or "").strip()
    # trust_env=False: no proxy from the environment may carry the request
    # somewhere other than the address that was checked.
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as http:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                parsed = urlparse(current)
                host = (parsed.hostname or "").lower()
                link_port = parsed.port
            except ValueError as exc:
                raise EmojiUploadError("that image link isn't a valid link.") from exc
            if parsed.scheme not in {"http", "https"} or not host:
                raise EmojiUploadError("the image link has to be a public http(s) link.")
            if parsed.username or parsed.password:
                raise EmojiUploadError("the image link can't contain a login.")
            address = await _public_address(host)
            port = link_port or (443 if parsed.scheme == "https" else 80)
            pinned_host = f"[{address}]" if ":" in address else address
            pinned = parsed._replace(netloc=f"{pinned_host}:{port}").geturl()
            host_header = host if link_port is None else f"{host}:{link_port}"
            extensions = {"sni_hostname": host} if parsed.scheme == "https" else {}
            try:
                async with http.stream(
                    "GET", pinned, headers={"Host": host_header}, extensions=extensions
                ) as resp:
                    _check_peer(resp, address)
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("location") or ""
                        if not location:
                            raise EmojiUploadError("that link redirects nowhere.")
                        current = urljoin(current, location)
                        continue
                    if resp.status_code != 200:
                        raise EmojiUploadError(
                            f"couldn't download that image (http {resp.status_code})."
                        )
                    declared = resp.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > MAX_SOURCE_BYTES:
                        raise EmojiUploadError("that image is too big to download.")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_SOURCE_BYTES:
                            raise EmojiUploadError("that image is too big to download.")
            except httpx.HTTPError as exc:
                raise EmojiUploadError(
                    f"couldn't download that image ({type(exc).__name__})."
                ) from exc
            content = bytes(buf)
            if not _sniff_image_mime(content):
                raise EmojiUploadError("that link isn't an image.")
            return content
    raise EmojiUploadError("that link redirects too many times.")


# ------------------------------------------------------------------ upload
async def workspace_api_base(user_client: Any) -> str:
    """https://<workspace>.slack.com/api/ for Boi's session, or slack.com."""
    if user_client is not None:
        try:
            auth = await user_client.auth_test()
            url = str(auth.get("url") or "")
            host = (urlparse(url).hostname or "").lower()
            if urlparse(url).scheme == "https" and host.endswith(".slack.com"):
                return f"https://{host}/api/"
        except Exception as exc:  # noqa: BLE001
            logger.debug("auth.test for emoji upload failed: %s", exc)
    return "https://slack.com/api/"


def _explain(code: str, name: str) -> str:
    template = _ERRORS.get(code)
    if template:
        return template.format(name=inline_code(name))
    return f"slack refused the emoji ({escape_mrkdwn(str(code or 'unknown error'))})."


async def add_emoji(
    name: str,
    image: PreparedImage,
    credentials: SessionCredentials,
    api_base: str,
    *,
    sleep: Any = asyncio.sleep,
    still_allowed: Any = None,
) -> None:
    """POST emoji.add as Boi. Waits and retries when Slack rate limits.

    ``still_allowed`` is checked before every send, retries included, so
    switching uploads off stops a request that is waiting out a rate limit.
    """
    host = (urlparse(api_base).hostname or "").lower()
    if urlparse(api_base).scheme != "https" or not (
        host == "slack.com" or host.endswith(".slack.com")
    ):
        raise EmojiUploadError("refusing to send boi's login anywhere but slack.")
    url = api_base.rstrip("/") + "/emoji.add"
    ext = "gif" if image.mime == "image/gif" else "png"
    attempt = 0
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
        while True:
            if still_allowed is not None and not still_allowed():
                raise EmojiUploadError("emoji uploads were turned off before this one was sent.")
            try:
                response = await http.post(
                    url,
                    headers={"Cookie": f"d={credentials.cookie}"},
                    data={"token": credentials.token, "mode": "data", "name": name},
                    files={"image": (f"{name}.{ext}", image.data, image.mime)},
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise EmojiUploadError("couldn't reach slack to add the emoji.") from exc
            except httpx.HTTPError as exc:
                raise EmojiUploadError(
                    f"slack didn't answer in time, so `:{inline_code(str(name))}:` may or may not have been added.",
                    uncertain=True,
                ) from exc
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = str(payload.get("error") or "")
            limited = response.status_code == 429 or code == "ratelimited"
            if limited and attempt < MAX_RATE_LIMIT_RETRIES:
                attempt += 1
                try:
                    wait = float(response.headers.get("retry-after") or 5)
                except ValueError:
                    wait = 5.0
                if wait > MAX_RETRY_WAIT:
                    # Retrying early would burn an attempt Slack said to hold.
                    raise EmojiUploadError(
                        f"slack is rate limiting emoji uploads. try again in about {int(wait)} seconds."
                    )
                await sleep(max(wait, 1.0))
                continue
            if limited:
                raise EmojiUploadError("slack is rate limiting emoji uploads. try again in a minute.")
            if response.status_code >= 500:
                # A gateway error doesn't say whether the write went through.
                raise EmojiUploadError(
                    f"slack answered http {response.status_code}, so `:{inline_code(str(name))}:` may or may not have been added.",
                    uncertain=True,
                )
            if response.status_code != 200:
                raise EmojiUploadError(f"slack answered http {response.status_code}.")
            if not payload.get("ok"):
                raise EmojiUploadError(_explain(code, name))
            return


# ------------------------------------------------------------------ log
def log_line(row: Mapping[str, Any]) -> str:
    who = f"<@{row.get('user_id')}>" if row.get("user_id") else "someone"
    name = inline_code(str(row.get("name") or "?"))
    kind = "animated emoji" if row.get("animated") else "emoji"
    where = f" in <#{row['channel_id']}>" if row.get("channel_id") else ""
    status = row.get("status")
    if status == "added":
        return f":{name}: `:{name}:` {kind} added by {who}{where}"
    if status == "pending":
        return f"`:{name}:` {kind} was being added for {who}{where} (no answer from slack recorded)"
    if status == "unknown":
        return f"`:{name}:` may have been added for {who}{where}: {escape_mrkdwn(str(row.get('error') or 'no answer from slack'))}"
    reason = escape_mrkdwn(str(row.get("error") or "").strip())
    return f"`:{name}:` was not added for {who}{where}: {reason}"
