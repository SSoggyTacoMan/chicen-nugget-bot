"""The tools the AI model can call.

Every tool returns a short human/model readable string. Owner-only tools are
checked here against the real Slack sender, not just the prompt.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email
import email.header
import fnmatch
import html
import imaplib
import io
import json
import logging
import os
import random
import re
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dt_time
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, unquote, urlencode, urlparse

import httpx
from slack_sdk.web.async_client import AsyncWebClient

from bot import (
    almanac,
    ambient,
    emoji_export,
    emoji_upload,
    freedom,
    games,
    image_access,
    integrations,
    lastfm,
    message_stats,
    slack_canvas,
)
from bot.ai import image_overlay, images, tts
from bot.ai.browser import BrowserError, BrowserManager
from bot.ai.gate import IMAGE_CHECK_DOWN, Gate
from bot.ai.sandbox import SandboxError, SandboxManager, safe_env, safe_name
from bot.ai.thread_summary import (
    format_digest,
    summarize_thread,
    thread_permalink,
)
from bot.api_keys import (
    API_SERVICES,
    api_key_status,
    api_service,
    api_token,
    auth_headers,
    save_api_token,
)
from bot.boi_delivery import boi_customization
from bot.config import Settings
from bot.db import Database
from bot.features import ai_tasks, spawn
from bot.features.nuggets import EIGHT_BALL_ANSWERS, random_fact
from bot.features.stats import (
    collect_system_diagnostics,
    format_stats,
    format_system_diagnostics,
)
from bot.google_oauth import google_access_token
from bot.identity import assistant_name
from bot.owner_posting import deactivate_owner_posting
from bot.reminders import confirmation_text, create_reminder, dm_target, reminder_line
from bot.runtime import runtime
from bot.slack_api import (
    _download_capped,
    _looks_like_html,
    _slack_file_auth,
    _sniff_image_mime,
    all_channels,
    all_usergroups,
    all_users,
    app_manage_url,
    channel_info,
    ensure_usergroup_member,
    ensure_usergroup_not_member,
    error_code,
    granted_scopes,
    is_private_host,
    is_slack_file_url,
    post,
    public_http,
    react,
    slack_host_filter,
    user_display,
    user_info,
    usergroup_members,
)
from bot.utils import dice
from bot.utils.proc import communicate_capped, make_child_limits
from bot.utils.text import (
    check_http_url,
    disarm_broadcasts,
    escape_mrkdwn,
    extract_id,
    format_mrkdwn,
    inline_code,
    redact_error,
)
from bot.utils.timeparse import format_when, parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

MAX_TOOL_RESULT = 7000
# Notes files are append-only markdown per topic; cap the file so a long-lived
# instance cannot grow them forever, and cap per-file reads during recall.
MAX_NOTE_FILE_CHARS = 100_000
MAX_NOTE_READ_CHARS = 65_536


FETCH_WINDOW = 6000
FETCH_FULL_CAP = 400_000


def window_page_text(full: str, offset: int = 0, find: str = "") -> str:
    """One readable slice of a long page, with a footer saying what is left.

    Tool results are clipped to ``MAX_TOOL_RESULT``, so a long page used to
    stop mid-document with no hint that more existed. The model now sees the
    total length and can page with ``offset`` or jump with ``find``.
    """
    total = len(full)
    find = (find or "").strip()
    if find:
        low = full.lower()
        needle = find.lower()
        spans: list[tuple[int, int]] = []
        pos = low.find(needle)
        while pos != -1 and len(spans) < 12:
            start = max(0, pos - 500)
            end = min(total, pos + len(needle) + 1100)
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((start, end))
            pos = low.find(needle, pos + len(needle))
        if not spans:
            return f"no match for {find!r} in this page ({total} chars). try another phrase or read it with offset."
        parts: list[str] = []
        used = 0
        for start, end in spans:
            chunk = full[start:end]
            if used + len(chunk) > FETCH_WINDOW - 200:
                chunk = chunk[: max(0, FETCH_WINDOW - 200 - used)]
            if not chunk:
                break
            parts.append(f"[chars {start}-{start + len(chunk)}]\n{chunk}")
            used += len(chunk)
        return "\n\n...\n\n".join(parts) + f"\n\n[matches for {find!r}; page is {total} chars]"
    offset = max(0, min(int(offset or 0), total))
    end = min(total, offset + FETCH_WINDOW)
    body = full[offset:end]
    if offset == 0 and end >= total:
        return body
    footer = f"\n\n[chars {offset}-{end} of {total}"
    footer += f"; call fetch_url again with offset={end} for more]" if end < total else "; end of page]"
    return body + footer
MAX_API_BODY_BYTES = 1_000_000
MAX_API_RESPONSE_BYTES = 5_000_000
# Drive file downloads are streamed and capped: we only ever return the first
# 6000 chars, so reading more is pure waste (files can be terabytes).
MAX_DRIVE_READ_BYTES = 2_000_000
MAX_PUSH_FILES = 100
MAX_PUSH_FILE_BYTES = 5_000_000
SECRET_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "credentials*",
    "secrets*",
)
# A sandbox can edit its own .git/config. URL rewrites, includes and custom
# transports can redirect the push (and the token) somewhere else, so the push
# refuses any local config that could do that.
DANGEROUS_GIT_CONFIG_PREFIXES = (
    "url.",
    "credential.",
    "http.",
    "include.",
    "includeif.",
    "protocol.",
)
DANGEROUS_GIT_CONFIG_KEYS = {
    "core.askpass",
    "core.gitproxy",
    "core.hookspath",
    "core.sshcommand",
}
# Git hands the askpass helper a prompt containing the URL it is about to use.
# Only answer when that URL is exactly github.com, so a rewritten push target
# cannot receive the token.
ASKPASS_SCRIPT = """#!/bin/sh
host=$(printf '%s\\n' "$1" | sed -n "s/.*'https:\\/\\/\\([^'\\/]*\\).*/\\1/p")
host=${host##*@}
if [ "$host" != "github.com" ]; then
  exit 0
fi
case "$1" in
  *Username*) printf '%s\\n' "x-access-token" ;;
  *Password*) printf '%s\\n' "$GITHUB_TOKEN" ;;
  *) printf '\\n' ;;
esac
"""


def risky_git_config(output: str) -> list[str]:
    """Local git config keys that could redirect a push or its credential."""
    risky: list[str] = []
    for line in (output or "").splitlines():
        key = line.split("=", 1)[0].strip().lower()
        if not key:
            continue
        if key in DANGEROUS_GIT_CONFIG_KEYS or key.startswith(
            DANGEROUS_GIT_CONFIG_PREFIXES
        ):
            risky.append(key)
    return sorted(set(risky))
WEATHER_CODES = {
    0: "clear",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "violent rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "heavy thunderstorm with hail",
}


def _read_capped(path: Path, limit: int) -> str:
    """Read at most `limit` chars of a text file without loading it whole."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return fh.read(limit)


def _notes_dir(settings: Settings) -> Path:
    p = settings.data_dir / "notes"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _sanitize_topic(topic: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "", topic.strip().lower())
    return cleaned or "general"


def _list_note_files(settings: Settings) -> list[Path]:
    d = _notes_dir(settings)
    root = d.resolve()
    files: list[Path] = []
    for f in sorted(d.glob("*.md")):
        if f.is_symlink() or not f.is_file():
            continue
        if f.resolve().parent != root:
            continue
        files.append(f)
    return files


def _rewrite_note_file(settings: Settings, f: Path, lines: list[str]) -> None:
    """Rewrite a note file, refusing anything outside the notes directory."""
    root = _notes_dir(settings).resolve()
    target = f.resolve()
    if target.parent != root or target.suffix != ".md":
        raise OSError(f"refusing to write outside the notes directory: {f.name}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _drop_empty_note_file(f: Path, kept: list[str], had_bullets: bool) -> None:
    """Remove a topic file that existed only for the bullets just deleted."""
    if not had_bullets:
        return
    remaining = [
        line
        for line in kept
        if line.strip()
        and line.strip() != "---"
        and not line.strip().lower().startswith("description:")
        and not line.lstrip().startswith("#")
    ]
    if remaining:
        return
    # The file existed only for those bullets. Drop the empty topic too so the
    # notes index stops advertising it.
    try:
        f.unlink()
    except OSError as exc:
        logger.debug("could not remove empty note file %s: %s", f.name, exc)


def prune_note_bullets(settings: Settings, needle: str) -> int:
    """Remove markdown note bullets containing ``needle``. Returns lines pruned."""
    q_lower = needle.strip().lower()
    if not q_lower:
        return 0
    pruned = 0
    for f in _list_note_files(settings):
        try:
            # never load a pathological legacy file whole; skip it instead of
            # truncating (rewriting would drop the unseen tail)
            if f.stat().st_size > 1_000_000:
                logger.warning("skipping oversized note file %s during prune", f.name)
                continue
            lines = f.read_text(encoding="utf-8").splitlines()
            had_bullets = any(line.strip().startswith("- ") for line in lines)
            kept = [
                line
                for line in lines
                if not (line.strip().startswith("- ") and q_lower in line.lower())
            ]
            if len(kept) != len(lines):
                _rewrite_note_file(settings, f, kept)
                pruned += len(lines) - len(kept)
                _drop_empty_note_file(f, kept, had_bullets)
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("could not clean note file %s: %s", f.name, exc)
    return pruned


def forget_note_bullet(settings: Settings, topic: str, text: str) -> int:
    """Remove one exact bullet from one topic file. Returns lines pruned.

    The note ID path must not scan every note file: short note text would
    otherwise delete look-alike bullets from unrelated topics.
    """
    topic = _sanitize_topic(topic)
    target = f"- {text.strip()}".strip()
    if target == "-":
        return 0
    f = _notes_dir(settings) / f"{topic}.md"
    if not f.exists() or f.is_symlink():
        return 0
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
        had_bullets = any(line.strip().startswith("- ") for line in lines)
        kept = [line for line in lines if line.strip() != target]
        if len(kept) == len(lines):
            return 0
        _rewrite_note_file(settings, f, kept)
        _drop_empty_note_file(f, kept, had_bullets)
        return len(lines) - len(kept)
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("could not clean note file %s: %s", f.name, exc)
        return 0


def _notes_index(settings: Settings) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for f in _list_note_files(settings):
        desc = ""
        try:
            head = f.read_text(encoding="utf-8")[:1000]
            m = re.search(r"^description:[ \t]*(.+)$", head, re.MULTILINE)
            if m:
                desc = m.group(1).strip()
            elif head:
                first = [
                    line.strip("# -")
                    for line in head.splitlines()
                    if line.strip() and not line.startswith("---")
                ]
                if first:
                    desc = first[0][:80]
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("failed reading note %s: %s", f.name, exc)
        out.append({"file": f.name, "topic": f.stem, "description": desc or "(no description)"})
    return out


def _current_conversation(ctx: ToolContext) -> str:
    """Best-effort conversation key for a tool turn.

    ``Agent.reply`` sets this explicitly. The fallback matters for approval
    cards, which rebuild a ToolContext from the pending action without the
    original field.
    """
    explicit = str(getattr(ctx, "conversation", "") or "")
    if explicit:
        return explicit
    if ctx.is_dm:
        if ctx.thread_ts:
            return f"dm:{ctx.user_id}:{ctx.thread_ts}"
        return f"dm:{ctx.user_id}"
    if ctx.channel_id:
        return f"ch:{ctx.channel_id}:{ctx.thread_ts or ''}"
    return ""


def get_user_memory_prompt(db: Database | None, settings: Settings, user_id: str) -> str:
    if not db:
        return "none"
    if user_id != settings.owner_user_id:
        # Private memory follows the same rule as the private tools: an admin
        # only gets it with ADMIN_PRIVATE_ACCESS, and moderators/guests never do.
        allowed = settings.is_admin(user_id) and bool(
            getattr(settings, "admin_private_access", False)
        )
        if not allowed:
            return "none"

    sections: list[str] = []
    idx = _notes_index(settings)
    if idx:
        topics_str = ", ".join(f"{item['topic']} ({item['description']})" for item in idx)
        sections.append(f"stored topic files in data/notes/: {topics_str}")

    notes = db.user_notes(user_id, limit=25)
    if not notes:
        notes = db.user_notes(settings.owner_user_id, limit=25) or db.recent_notes(limit=25)
    if notes:
        note_lines = [f"- [id:{n['id']}] {n['text']}" for n in reversed(notes)]
        sections.append("durable memory notes:\n" + "\n".join(note_lines))

    if not sections:
        return "none stored yet"
    return "\n\n".join(sections)


@dataclass
class _PostRoute:
    """Where a message goes, and how Slack should render the sender."""

    client: AsyncWebClient | None = None
    customize: dict[str, str] | None = None
    native_owner: bool = False
    error: str | None = None


@dataclass
class ToolContext:
    db: Database
    settings: Settings
    client: AsyncWebClient
    user_client: AsyncWebClient | None
    bot_user_id: str
    user_id: str
    channel_id: str | None
    thread_ts: str | None
    is_dm: bool
    is_owner: bool
    is_admin: bool
    is_user_identity: bool = False
    bot_client: AsyncWebClient | None = None
    owner_client: AsyncWebClient | None = None
    assistant_user_id: str = ""
    ephemeral: bool = False
    trigger_text: str = ""
    context_text: str = ""
    message_ts: str | None = None
    loaded_tools: set[str] = field(default_factory=set)
    delegate_depth: int = 0
    approval_token: str = ""
    conversation: str = ""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip += 1
        elif tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section", "article"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg"} and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def _decode_mime(val: str | None) -> str:
    if not val:
        return ""
    try:
        parts = email.header.decode_header(val)
        out = []
        for b, enc in parts:
            if isinstance(b, bytes):
                out.append(b.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(str(b))
        return "".join(out)
    except Exception:
        return str(val)


def _extract_mime_body(msg: email.message.Message, max_len: int = 2000) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            cdisp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in cdisp:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body = payload.decode(charset, errors="replace")
                    break
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        raw_html = payload.decode(charset, errors="replace")
                        parser = _TextExtractor()
                        parser.feed(raw_html[:30000])
                        body = "".join(parser.parts)
                        break
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")

    lines = [line.strip() for line in body.splitlines() if line.strip()]
    return "\n".join(lines)[:max_len]


# never download a whole message larger than this; headers only are fetched
MAX_EMAIL_BYTES = 5_000_000


def _fetch_message(client: Any, num: Any) -> tuple[Any, bool]:
    """Fetch a message, skipping the body of oversized mail.

    Returns (message, oversized). An oversized message comes back as headers
    only, so a 100MB attachment never crosses the wire.
    """
    size = 0
    try:
        typ, size_data = client.fetch(num, "(RFC822.SIZE)")
        if typ == "OK" and size_data and size_data[0]:
            m = re.search(rb"RFC822\.SIZE (\d+)", size_data[0])
            if m:
                size = int(m.group(1))
    except Exception:  # noqa: BLE001 - fall through to the plain fetch
        size = 0
    if size > MAX_EMAIL_BYTES:
        typ, data = client.fetch(num, "(BODY.PEEK[HEADER])")
        if typ == "OK" and data and isinstance(data[0], tuple):
            return email.message_from_bytes(data[0][1]), True
        return None, True
    typ, data = client.fetch(num, "(RFC822)")
    if typ == "OK" and data and isinstance(data[0], tuple):
        return email.message_from_bytes(data[0][1]), False
    return None, False


def _sync_imap_op(
    host: str,
    port: int,
    user: str,
    password: str,
    folder: str,
    action: str,
    query: str,
    email_id: str,
    limit: int,
) -> str:
    try:
        client = imaplib.IMAP4_SSL(host, port, timeout=15)
    except Exception as exc:
        return _error(f"failed to connect to imap server {host}:{port}: {redact_error(str(exc), 160)}")

    try:
        typ, _ = client.login(user, password)
        if typ != "OK":
            return _error("imap login failed (check credentials or app password)")
        typ, _ = client.select(folder or "INBOX", readonly=True)
        if typ != "OK":
            return _error(f"could not open mailbox folder {folder or 'INBOX'}")

        if action == "read" or email_id:
            target_id = email_id or query
            if not target_id:
                return _error("email_id is required to read email")
            msg, oversized = _fetch_message(client, target_id)
            if msg is None:
                return _error(f"email #{target_id} not found")
            info = {
                "id": target_id,
                "from": _decode_mime(msg.get("From")),
                "to": _decode_mime(msg.get("To")),
                "subject": _decode_mime(msg.get("Subject")),
                "date": msg.get("Date"),
                "body": _extract_mime_body(msg, max_len=4000),
            }
            if oversized:
                info["truncated"] = f"message is larger than {MAX_EMAIL_BYTES} bytes; only headers were fetched"
            return _json(info)

        if action == "search" and query:
            safe_q = query.replace('"', "")
            criterion = f'(TEXT "{safe_q}")'
        elif action == "recent":
            criterion = "ALL"
        else:
            criterion = "UNSEEN"

        typ, data = client.search(None, criterion)
        if typ != "OK":
            return _error("imap search failed")

        msg_nums = data[0].split()
        if not msg_nums:
            desc = "unread" if criterion == "UNSEEN" else f"matching '{query}'" if query else "recent"
            return f"no {desc} emails found in {folder or 'INBOX'}."

        selected = msg_nums[-limit:]
        selected.reverse()

        emails = []
        for num in selected:
            msg, oversized = _fetch_message(client, num)
            if msg is not None:
                entry = {
                    "id": num.decode("ascii", errors="replace") if isinstance(num, bytes) else str(num),
                    "from": _decode_mime(msg.get("From")),
                    "subject": _decode_mime(msg.get("Subject")),
                    "date": msg.get("Date"),
                    "snippet": _extract_mime_body(msg, max_len=250),
                }
                if oversized:
                    entry["truncated"] = True
                emails.append(entry)

        return _json(emails)
    except Exception as exc:
        return _error(f"imap error: {redact_error(str(exc), 200)}")
    finally:
        try:
            client.close()
            client.logout()
        except Exception:
            pass


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:MAX_TOOL_RESULT]


def _pick(values: list[Any] | None, index: int, default: Any = "?") -> Any:
    if not values or index >= len(values):
        return default
    return values[index]


def _error(message: str) -> str:
    return _json({"error": message})


def _int_arg(args: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    """Clamp a model-supplied integer; garbage falls back to the default
    instead of failing the whole tool call on int('lots')."""
    try:
        value = int(args.get(key) or default)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


_INSPECT_SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "data"}
_INSPECT_MAX_FILE_BYTES = 512_000
_INSPECT_MAX_MATCHES = 60
_INSPECT_MAX_LINE_CHARS = 2000
_INSPECT_SEARCH_TIMEOUT = 25.0


def _inspect_list_sync(target_path: Path, repo_root: Path, is_forbidden: Any) -> str:
    entries = []
    for item in sorted(target_path.iterdir()):
        if item.name.startswith(".") and item.name in {".git", ".pytest_cache", ".mypy_cache"}:
            continue
        if item.name in {"__pycache__", ".venv", "venv", "node_modules"}:
            continue
        if is_forbidden(item):
            continue
        suffix = "/" if item.is_dir() else ""
        entries.append(f"{item.relative_to(repo_root)}{suffix}")
    return "\n".join(entries[:150]) or "(empty directory)"


def _inspect_read_sync(target_path: Path, offset: int, limit: int) -> str:
    lines = target_path.read_text(encoding="utf-8", errors="replace").splitlines()
    slice_lines = lines[offset - 1 : offset - 1 + limit]
    return "\n".join(f"{i}: {line}" for i, line in enumerate(slice_lines, start=offset))


def _inspect_search_sync(repo_root: Path, pattern: str, is_forbidden: Any) -> str:
    """Blocking repo search for inspect_code; always runs in a worker thread."""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)
    matches: list[str] = []
    for p in repo_root.rglob("*"):
        if not p.is_file() or p.is_symlink() or is_forbidden(p):
            continue
        rel = p.relative_to(repo_root)
        if any(bad in set(rel.parts) for bad in _INSPECT_SKIP_DIRS):
            continue
        if p.stat().st_size > _INSPECT_MAX_FILE_BYTES:
            continue
        try:
            content_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        for idx, line in enumerate(content_lines, 1):
            # skip very long lines: bounds regex backtracking work per line
            if len(line) > _INSPECT_MAX_LINE_CHARS:
                continue
            if rx.search(line):
                matches.append(f"{rel}:{idx}: {line.strip()}")
                if len(matches) >= _INSPECT_MAX_MATCHES:
                    break
        if len(matches) >= _INSPECT_MAX_MATCHES:
            break
    if not matches:
        return f"no matches for pattern: {pattern}"
    return "\n".join(matches)[:MAX_TOOL_RESULT]


async def _get_json_capped(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    max_bytes: int = MAX_API_RESPONSE_BYTES,
) -> tuple[int, Any]:
    """GET a JSON document, streaming and stopping past max_bytes.

    Returns (status, parsed-json-or-None). None on non-200 or oversized body,
    so a huge doc/sheet/mail never gets buffered whole.
    """
    async with http.stream("GET", url, params=params) as resp:
        status = resp.status_code
        if status != 200:
            return status, None
        declared = resp.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            return status, None
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return status, None
    try:
        return status, json.loads(bytes(buf))
    except ValueError:
        return status, None


def _google_api_error(service: str, response: Any) -> str:
    """A short Google API error with the fix for the two setup failures."""
    body = str(getattr(response, "text", "") or "")
    lowered = body.lower()
    if response.status_code == 403 and (
        "has not been used" in lowered
        or "is disabled" in lowered
        or "service_disabled" in lowered
    ):
        return _error(
            f"{service} is turned off in the Google Cloud project. enable that API, "
            "give it a minute, then retry."
        )
    if response.status_code == 403 and (
        "insufficient" in lowered or "scope" in lowered
    ):
        return _error(
            f"{service} needs a Google permission the saved token doesn't have. run "
            "`/nugget setup google link`, tick every box, and reconnect."
        )
    if response.status_code == 401:
        return _error(
            f"{service} rejected the Google token. run `/nugget setup google link` "
            "and reconnect."
        )
    return _error(f"{service} error ({response.status_code}): {body[:300]}")


def _docs_text(elements: list[dict[str, Any]]) -> str:
    """Flatten a Docs API body into readable text, including simple tables."""
    parts: list[str] = []
    for element in elements or []:
        paragraph = element.get("paragraph") or {}
        for run in paragraph.get("elements") or []:
            text = (run.get("textRun") or {}).get("content")
            if isinstance(text, str):
                parts.append(text)
        table = element.get("table") or {}
        for row in table.get("tableRows") or []:
            cells = [
                _docs_text(cell.get("content") or []).strip()
                for cell in row.get("tableCells") or []
            ]
            if any(cells):
                parts.append(" | ".join(cells) + "\n")
    return "".join(parts)


def _sheet_safe(value: str) -> str:
    """Stop a cell from being interpreted as a formula (CSV/Sheets injection)."""
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _task_due(raw: str) -> str:
    """Tasks wants RFC3339; a bare date means midnight UTC."""
    text = (raw or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return f"{text}T00:00:00.000Z"
    return text


def _free_slots(
    now: datetime,
    *,
    days: int,
    duration: int,
    start_hour: int,
    end_hour: int,
    blocks: list[tuple[datetime, datetime]],
    tz: Any,
) -> list[str]:
    """Scan weekday working hours for gaps that fit ``duration`` minutes."""
    slots: list[str] = []
    for offset in range(days):
        day = now.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        cursor = datetime.combine(day, dt_time(start_hour), tzinfo=tz)
        day_end = datetime.combine(day, dt_time(end_hour), tzinfo=tz)
        while cursor + timedelta(minutes=duration) <= day_end:
            candidate_end = cursor + timedelta(minutes=duration)
            if cursor < now:
                cursor += timedelta(minutes=15)
                continue
            if not any(start < candidate_end and cursor < end for start, end in blocks):
                slots.append(cursor.isoformat(timespec="minutes"))
                if len(slots) >= 5:
                    return slots
            cursor += timedelta(minutes=30)
    return slots


# Common ways people describe a capability, mapped to the tools that provide it.
# The alias table is only a ranking hint; the tool's own name and description
# still contribute.
_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "image": ("generate_image", "make_chart", "export_emoji"),
    "gif": ("add_emoji",),
    "draw": ("generate_image",),
    "edit": ("generate_image",),
    "picture": ("generate_image",),
    "photo": ("generate_image",),
    "overlay": ("overlay_image",),
    "composite": ("overlay_image",),
    "sticker": ("overlay_image",),
    "watermark": ("overlay_image",),
    "hat": ("overlay_image",),
    "badge": ("overlay_image",),
    "layer": ("overlay_image",),
    "chart": ("make_chart",),
    "graph": ("make_chart",),
    "plot": ("make_chart",),
    "deck": ("make_deck",),
    "slides": ("make_deck", "google_slides"),
    "presentation": ("make_deck", "google_slides"),
    "calendar": ("google_calendar",),
    "meeting": ("google_calendar",),
    "rsvp": ("google_calendar",),
    "free slot": ("google_calendar",),
    "availability": ("google_calendar",),
    "meet link": ("google_calendar",),
    "schedule": (
        "google_calendar",
        "remind",
        "schedule_task",
        "manage_scheduled_messages",
        "manage_scheduled_tasks",
    ),
    "email": ("gmail", "check_emails"),
    "mail": ("gmail", "check_emails"),
    "inbox": ("gmail", "check_emails"),
    "reply": ("gmail",),
    "draft": ("gmail",),
    "attachment": ("gmail", "google_drive", "ocr_document"),
    "drive": ("google_drive",),
    "upload": ("google_drive", "add_emoji"),
    "share": ("google_drive",),
    "document": ("google_docs", "google_drive", "ocr_document", "canvas_read"),
    "docs": ("google_docs", "google_drive"),
    "doc": ("google_docs", "google_drive"),
    "sheet": ("google_sheets",),
    "sheets": ("google_sheets",),
    "spreadsheet": ("google_sheets",),
    "task": ("manage_tasks", "google_tasks", "schedule_task"),
    "todo": ("manage_tasks", "google_tasks"),
    "contact": ("google_contacts",),
    "person": ("google_contacts",),
    "youtube": ("google_api",),
    "maps": ("google_api",),
    "directions": ("google_api",),
    "travel": ("google_api",),
    "route": ("google_api",),
    "places": ("google_api",),
    "nearby": ("google_api",),
    "translate": ("google_api",),
    "translation": ("google_api",),
    "books": ("google_api",),
    "search console": ("google_search_console",),
    "seo": ("google_search_console",),
    "analytics": ("google_analytics",),
    "traffic": ("google_analytics",),
    "visitors": ("google_analytics",),
    "canvas": ("canvas_read", "canvas_create", "canvas_edit", "canvas_sections", "canvas_list"),
    "pdf": ("ocr_document",),
    "ocr": ("ocr_document",),
    "browser": ("browser",),
    "browse": ("browser",),
    "page": ("browser",),
    "website": ("browser", "http_status"),
    "click": ("browser",),
    "form": ("browser", "spawn_form_button"),
    "modal": ("spawn_form_button",),
    "suggestion": ("spawn_suggestion_box",),
    "anonymous": ("spawn_suggestion_box",),
    "counter": ("spawn_counter",),
    "raffle": ("spawn_raffle",),
    "giveaway": ("spawn_raffle",),
    "claim": ("spawn_claim_button", "spawn_shift_board"),
    "shift": ("spawn_shift_board",),
    "slot": ("spawn_shift_board",),
    "role": ("spawn_role_picker", "manage_usergroups"),
    "manage roles": ("spawn_role_picker",),
    "roles": ("spawn_role_picker",),
    "ping group": ("spawn_group_button", "spawn_role_picker", "manage_usergroups"),
    "anchor": ("manage_anchors",),
    "help channel": ("manage_help_channels",),
    "unban": ("manage_bans",),
    "ban": ("manage_bans",),
    "scheduled message": ("manage_scheduled_messages",),
    "scheduled task": ("manage_scheduled_tasks",),
    "rename": ("manage_channel",),
    "archive": ("manage_channel",),
    "scrape": ("browser",),
    "webpage": ("browser", "fetch_url"),
    "merge": ("github_write",),
    "pull request": ("github_write",),
    "pr": ("github_write",),
    "push": ("github_write",),
    "commit": ("github_write", "sandbox"),
    "branch": ("github_write", "sandbox"),
    "review": ("github_write",),
    "sandbox": ("sandbox",),
    "shell": ("sandbox",),
    "command": ("sandbox",),
    "terminal": ("sandbox",),
    "code": ("sandbox", "run_code", "inspect_code"),
    "repo": ("clone_repo", "inspect_code", "github_info"),
    "clone": ("clone_repo",),
    "deploy": ("system_diagnostics",),
    "diagnostics": ("system_diagnostics",),
    "server": ("system_diagnostics",),
    "stats": ("get_stats",),
    "statistics": ("get_stats",),
    "settings": ("bot_config", "nugget_command"),
    "config": ("bot_config", "nugget_command"),
    "access": ("pending_access_requests", "image_access"),
    "emoji": ("export_emoji", "add_emoji", "overlay_image"),
    "voice": ("speak",),
    "tts": ("speak",),
    "holiday": ("public_holidays",),
    "hackatime": ("hackatime_stats",),
    "news": ("hacker_news",),
    "http": ("http_status",),
    "status": ("http_status", "system_diagnostics"),
    "mac": ("mac_control",),
    "screenshot": ("mac_control", "browser"),
    "activity": ("slack_activity",),
    "channel": ("manage_channel",),
    "topic": ("manage_channel",),
    "invite": ("manage_channel",),
    "bookmark": ("manage_bookmarks",),
    "faq": ("faq_lookup", "manage_faq"),
    "briefing": ("daily_briefing",),
    "setup": ("integration_setup",),
    "connect": ("integration_setup",),
    "api": ("api_request",),
    "mcp": ("mcp_list", "mcp_call"),
    "music": ("now_playing", "music_stats"),
    "listening": ("now_playing", "music_stats"),
    "lastfm": ("now_playing", "music_stats"),
    "almanac": ("on_this_day",),
    "history": ("on_this_day",),
    "game": ("play_game",),
    "tictactoe": ("play_game",),
    "connect4": ("play_game",),
    "focus": ("freedom",),
    "freedom": ("freedom",),
    "scheduled": ("schedule_task",),
    "model context protocol": ("mcp_list", "mcp_call"),
    "snippet": ("get_snippet", "list_snippets", "manage_snippet"),
    "macro": ("get_snippet", "list_snippets"),
    "canned": ("get_snippet", "list_snippets"),
    "skill": ("skill_search", "skill_read"),
    "playbook": ("skill_search", "skill_read"),
    "procedure": ("skill_search", "skill_read"),
    "pfp": ("fetch_user_avatar", "generate_image", "overlay_image"),
    "avatar": ("fetch_user_avatar", "generate_image", "overlay_image"),
    "profile picture": (
        "fetch_user_avatar",
        "lookup_user",
        "generate_image",
        "overlay_image",
    ),
}

_TOOL_STOP_WORDS = {
    "a", "add", "an", "and", "are", "browse", "can", "check", "create",
    "delete", "do", "find", "for", "from", "get", "i", "in", "is", "it",
    "list", "look", "make", "me", "my", "of", "on", "open", "or", "please",
    "read", "request", "run", "search", "send", "show", "some", "that", "the",
    "this", "to", "update", "use", "view", "with", "you",
}


def _tool_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _tool_score(query: str, name: str, description: str) -> int:
    """Rough relevance score for ``find_tools``; no model call needed."""
    cleaned = (query or "").lower().strip()
    if not cleaned:
        return 0
    words = set(_tool_tokens(cleaned)) - _TOOL_STOP_WORDS
    name_words = set(_tool_tokens(name.replace("_", " ")))
    description_words = set(_tool_tokens(description))
    score = 0
    if cleaned in name.replace("_", " ").lower():
        score += 12
    score += 6 * len(words & name_words)
    score += 2 * len(words & description_words)
    for phrase, names in _TOOL_ALIASES.items():
        if phrase in cleaned and name in names:
            score += 8
    for word in words:
        if word in name:
            score += 2
    return score


def _need_owner(ctx: ToolContext) -> bool:
    return ctx.is_owner or ctx.is_admin


def _need_private(ctx: ToolContext) -> bool:
    """Owner-private integrations and memory.

    Admins are co-operators, not co-owners: by default they cannot read the
    owner's mail/calendar/github/mac or stored memories. Set
    ``ADMIN_PRIVATE_ACCESS=true`` to opt into the old owner-equivalent behavior.
    """
    if ctx.is_owner:
        return True
    if not ctx.is_admin:
        return False
    return bool(getattr(ctx.settings, "admin_private_access", False))


def _need_owner_only(ctx: ToolContext) -> bool:
    """Global configuration/integrations: never delegated to an admin."""
    return ctx.is_owner


# Settings that decide where owner credentials are sent. The model may show
# that they are configured, but should not echo the endpoint into chat.
_CREDENTIAL_DESTINATION_KEYS = frozenset(
    {
        "ai_router_base_url",
        "github_username",
        "google_client_id",
        "google_redirect_uri",
        "imap_host",
        "imap_port",
        "imap_user",
        "mac_bridge_url",
        "repo_url",
    }
)


def _private_denied(what: str) -> str:
    return _error(
        f"only the owner/admin can {what} (admins need ADMIN_PRIVATE_ACCESS=true)"
    )


def _default_repo(settings: Settings, db: Database | None = None) -> str:
    """`https://github.com/owner/repo` -> `owner/repo`, else empty."""
    repo = ""
    if db is not None:
        repo = integrations.github_config(db, settings).get("repo", "")
    if not repo:
        repo = getattr(settings, "repo_url", "") if isinstance(getattr(settings, "repo_url", ""), str) else ""
    match = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", repo or "")
    if match:
        return match.group(1).removesuffix(".git")
    if repo and re.fullmatch(r"[^/\s]+/[^/\s#?]+", repo.strip()):
        return repo.strip().removesuffix(".git")
    return ""


def _calendar_datetime(value: str, tz) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=tz)
    except ValueError:
        parsed = parse_when(value, tz=tz, require_rest=False)
        return parsed.when if parsed else None


def _tool_json(value: str) -> Any:
    """Return parsed JSON only when the tool result is a JSON object/array."""
    text = (value or "").strip()
    if not text.startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


_AVATAR_SIZES = (1024, 512, 230, 192, 132, 102, 88, 72, 48, 32, 24)
_ATTACHED_IMAGE_REFS = frozenset(
    {
        "attached",
        "attachment",
        "attachments",
        "attached image",
        "this",
        "this image",
        "this picture",
        "that",
        "that image",
        "the image",
        "image above",
        "above",
        "message",
        "thread",
        "current image",
    }
)
_EMOJI_TARGET_RE = re.compile(
    r":([A-Za-z0-9_+\-'.]+):|<a?:([A-Za-z0-9_+\-'.]+):[A-Za-z0-9]+>"
)


_KEYCAP_RE = re.compile(r"(?:[#*0-9]\ufe0f?\u20e3)+")


def _looks_like_emoji_target(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    if _KEYCAP_RE.fullmatch(text):
        return True
    if _EMOJI_TARGET_RE.fullmatch(text):
        return True
    targets = emoji_export.emoji_targets_in_text(text)
    return bool(targets) and not re.search(r"[A-Za-z0-9@]", text)


def _profile_avatar(profile: dict[str, Any] | None, *, size: int = 512) -> str:
    """Best available Slack avatar URL, preferring ``size``."""
    if not isinstance(profile, dict):
        return ""
    keys = [f"image_{size}"] + [
        f"image_{item}" for item in _AVATAR_SIZES if item != size
    ]
    keys.append("image_original")
    for key in keys:
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _posted_by_signature(ctx: ToolContext) -> str:
    """Credit the identity that composed an owner-name post, not the other one."""
    if ctx.is_user_identity and ctx.assistant_user_id:
        return f"_Sent by <@{ctx.assistant_user_id}>_"
    if ctx.bot_user_id:
        return f"_Sent by <@{ctx.bot_user_id}>_"
    return "_Sent by the bot app_"


def _sender_label(route: _PostRoute) -> str:
    if route.native_owner:
        return "your Slack profile (native post)"
    if route.customize:
        return "your name and avatar (bot message, app badge visible)"
    if getattr(runtime, "user_id", ""):
        return "Boi (delivered by the bot app)"
    return "the bot app"


def _owner_message_blocks(text: str, signature: str) -> list[dict[str, Any]] | None:
    """Small muted signature under an owner-posted message, via Block Kit."""
    if len(text) > 2900:
        return None  # section blocks cap at 3000 chars; fall back to plain text
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": signature}]},
    ]


def _numbers(values: Any) -> list[float]:
    if not isinstance(values, list):
        return []
    out: list[float] = []
    for value in values:
        try:
            out.append(float(value))
        except (TypeError, ValueError):
            continue
    return out


def parse_slack_ref(ref: str) -> tuple[str | None, str | None]:
    m = re.search(r"archives/([CDG][0-9A-Z]+)/p(\d{10})(\d{1,6})", ref)
    if m:
        return m.group(1), f"{m.group(2)}.{m.group(3)}"
    m_cid = re.search(r"[?&]cid=([CDG][0-9A-Z]+)", ref)
    m_ts = re.search(r"[?&]thread_ts=(\d+\.\d+)", ref)
    if m_cid and m_ts:
        return m_cid.group(1), m_ts.group(1)
    m_raw = re.match(r"([CDG][0-9A-Z]+):(\d+\.\d+)", ref.strip())
    if m_raw:
        return m_raw.group(1), m_raw.group(2)
    m_c = re.search(r"<#([CDG][0-9A-Z]+)", ref)
    if m_c:
        return m_c.group(1), None
    m_b = re.match(r"([CDG][0-9A-Z]+)$", ref.strip())
    if m_b:
        return m_b.group(1), None
    m_arch = re.search(r"archives/([CDG][0-9A-Z]+)(?!/\w)", ref)
    if m_arch:
        return m_arch.group(1), None
    return None, None


def parse_slack_thread_ref(ref: str) -> tuple[str | None, str | None]:
    cid, ts = parse_slack_ref(ref)
    if not cid:
        return None, None
    m_thread = re.search(r"[?&]thread_ts=(\d+\.\d+)", ref)
    if m_thread:
        return cid, m_thread.group(1)
    return cid, ts


class Toolbox:
    """Registry of model-callable tools."""

    # Tools that are safe for a non-owner guest. Everything else is guarded by
    # ``_need_owner`` in its handler, so sending it to the model for a guest is
    # wasted tokens (and invites calls that will always fail).
    GUEST_TOOLS: frozenset[str] = frozenset(
        {
            "get_weather",
            "roll_dice",
            "cancel_reminder",
            "lookup_user",
            "lookup_channel",
            "nugget_fact",
            "magic_8ball",
            "generate_image",
            "flaron",
            "export_emoji",
            "add_emoji",
            "public_holidays",
            "hackatime_stats",
            "dog_fact",
            "taco_recipe",
            "urban_dict",
            "manage_tasks",
            "faq_lookup",
        }
    )

    # Read-only tools for an unsaved secret chat. Nothing that stores, posts,
    # uploads, schedules or reaches into private integrations.
    SECRET_TOOLS: frozenset[str] = frozenset(
        {"search_web", "fetch_url", "get_weather", "roll_dice", "nugget_fact", "magic_8ball"}
    )

    # Deferred tools a non-owner may run when a per-channel policy grants them.
    # Keep this in sync with the extras ``Agent.reply`` builds.
    GUEST_EXTRA_TOOLS: frozenset[str] = frozenset({"summarize_thread"})

    # Tools that are not sent on every round. They still exist and still have
    # schemas; ``find_tools`` loads the matching few into the turn. The split is
    # deliberately conservative: everyday chat/search/reminder tools stay
    # always-on, and anything domain-specific, expensive or destructive can be
    # discovered by asking for it.
    DEFERRED_TOOLS: frozenset[str] = frozenset(
        {
            "manage_channel",
            "spawn_group_button",
            "spawn_role_picker",
            "spawn_poll",
            "spawn_raffle",
            "spawn_counter",
            "spawn_suggestion_box",
            "spawn_form_button",
            "spawn_claim_button",
            "spawn_shift_board",
            "spawn_signup",
            "spawn_link_button",
            "spawn_info_button",
            "spawn_access_button",
            "spawn_invite_button",
            "spawn_reminder_button",
            "manage_bookmarks",
            "manage_faq",
            "manage_scheduled_messages",
            "manage_scheduled_tasks",
            "manage_bans",
            "manage_anchors",
            "manage_help_channels",
            "manage_snippet",
            "spawn_checkin",
            "manage_usergroups",
            "canvas_read",
            "canvas_create",
            "canvas_edit",
            "canvas_sections",
            "canvas_list",
            "slack_activity",
            "google_calendar",
            "gmail",
            "google_drive",
            "google_docs",
            "google_sheets",
            "google_tasks",
            "google_contacts",
            "google_slides",
            "google_api",
            "google_search_console",
            "google_analytics",
            "mac_control",
            "pending_access_requests",
            "get_stats",
            "generate_image",
            "overlay_image",
            "fetch_user_avatar",
            "speak",
            "make_chart",
            "make_deck",
            "export_emoji",
            "add_emoji",
            "ocr_document",
            "public_holidays",
            "check_emails",
            "hackatime_stats",
            "github_info",
            "github_write",
            "run_code",
            "hacker_news",
            "http_status",
            "dog_fact",
            "taco_recipe",
            "urban_dict",
            "bot_config",
            "nugget_command",
            "image_access",
            "system_diagnostics",
            "inspect_code",
            "clone_repo",
            "sandbox",
            "api_request",
            "browser",
            "daily_briefing",
            "integration_setup",
            "list_snippets",
            "get_snippet",
            "mcp_list",
            "mcp_call",
            "now_playing",
            "music_stats",
            "on_this_day",
            "play_game",
            "freedom",
            "schedule_task",
        }
    )

    def secret_tool_names(self) -> frozenset[str]:
        mode = str(getattr(self.settings, "secret_chat_tools", "web") or "web").lower()
        if mode == "none":
            return frozenset()
        return self.SECRET_TOOLS

    def __init__(self, settings: Settings, db: Database | None = None) -> None:
        self.settings = settings
        self.db = db
        self._browser_manager: BrowserManager | None = None
        self._definitions_all: list[dict[str, Any]] | None = None
        self._definitions_core: list[dict[str, Any]] | None = None
        self._definitions_guest: list[dict[str, Any]] | None = None
        self._definitions_secret: list[dict[str, Any]] | None = None
        self._definitions_built_at = 0.0
        self._definitions_ttl = 300.0

    # ------------------------------------------------------------ definitions
    @property
    def definitions(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            self._definitions_all is None
            or now - self._definitions_built_at > self._definitions_ttl
        ):
            # Rebuild occasionally so enabling a service via /nugget setup shows
            # up without a restart, while avoiding a rebuild on every round.
            self._definitions_all = self._build_definitions()
            self._definitions_core = None
            self._definitions_guest = None
            self._definitions_secret = None
            self._definitions_built_at = now
        return self._definitions_all

    def definitions_for(
        self,
        *,
        is_owner: bool = True,
        ephemeral: bool = False,
        extra_tools: frozenset[str] = frozenset(),
        loaded_tools: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Tool schemas for this caller.

        The full set is ~42 KB of JSON, resent on every completion round. Guests
        can only use a small ungated subset, so trim it for them. Secret chats
        get an even smaller read-only set. ``extra_tools`` is how a guest gets
        thread summaries in an allowlisted channel without the rest of the
        owner toolbox.
        """
        if ephemeral:
            if self._definitions_secret is None:
                names = self.secret_tool_names()
                self._definitions_secret = [
                    item
                    for item in self.definitions
                    if item["function"]["name"] in names
                ]
            return self._definitions_secret
        if is_owner:
            if not loaded_tools:
                if self._definitions_core is None:
                    self._definitions_core = [
                        item
                        for item in self.definitions
                        if self._tool_name(item) not in self.DEFERRED_TOOLS
                    ]
                return self._definitions_core
            visible = self.core_tool_names() | set(loaded_tools)
            return [
                item
                for item in self.definitions
                if self._tool_name(item) in visible
            ]
        if extra_tools:
            names = set(self.GUEST_TOOLS) | set(extra_tools)
            return [
                item
                for item in self.definitions
                if item["function"]["name"] in names
            ]
        if self._definitions_guest is None:
            self._definitions_guest = [
                item
                for item in self.definitions
                if item["function"]["name"] in self.GUEST_TOOLS
            ]
        return self._definitions_guest

    @staticmethod
    def _tool_name(item: dict[str, Any]) -> str:
        return str((item.get("function") or {}).get("name") or "")

    def core_tool_names(self) -> frozenset[str]:
        """Names that are always sent to the model."""
        return frozenset(
            self._tool_name(item) for item in self.definitions
        ) - self.DEFERRED_TOOLS

    def all_tool_names(self) -> frozenset[str]:
        return frozenset(self._tool_name(item) for item in self.definitions)

    def definitions_named(self, names: Iterable[str]) -> list[dict[str, Any]]:
        wanted = set(names)
        return [
            item for item in self.definitions if self._tool_name(item) in wanted
        ]

    def _build_definitions(self) -> list[dict[str, Any]]:
        def tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                        "additionalProperties": False,
                    },
                },
            }

        tools = [
            tool(
                "schedule_task",
                "Schedule a prompt to run as a real agent turn later, in this channel or thread. "
                "Use for recurring or one-off jobs like a weekly summary or a later check. "
                "A reminder posts fixed text; this runs the agent.",
                {
                    "when": {
                        "type": "string",
                        "description": "When, e.g. 'in 2h', 'tomorrow 09:00', 'daily 09:00', 'weekly mon 18:00'.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "The task for the future agent turn.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Optional channel id or #name. Defaults to the current channel.",
                    },
                },
                ["when", "prompt"],
            ),
            tool(
                "freedom",
                "Optional freedom.to focus sessions via the owner's self-hosted API. Lists devices/sessions/schedules and starts or ends sessions only on the FREEDOM_DEVICE_NAMES allowlist. Never targets every device.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list_devices", "list_sessions", "list_schedules", "start_session", "end_session", "delete_schedule"],
                        "description": "What to do.",
                    },
                    "duration_minutes": {"type": "integer", "description": "Session length, 1-480."},
                    "devices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Device names or ids from list_devices. Omit for all allowlisted devices.",
                    },
                    "id": {"type": "integer", "description": "Session or schedule id to end/delete."},
                },
                ["action"],
            ),
            tool(
                "play_game",
                "Play tic-tac-toe or Connect 4 in the owner's DM. The engine owns the rules and the bot's move; this tool only starts, moves, shows or clears the game.",
                {
                    "action": {"type": "string", "enum": ["new", "move", "status", "quit"], "description": "Default status."},
                    "game": {"type": "string", "enum": ["tictactoe", "connect4"], "description": "Game for action=new. Default tictactoe."},
                    "move": {"type": "string", "description": "Square 1-9 for tic-tac-toe, column 1-7 for Connect 4, one letter for hangman, a five-letter word for wordle, or four colors (R G B Y O P) for mastermind."},
                },
                [],
            ),
            tool(
                "now_playing",
                "What the owner is listening to right now, or what they last played, via Last.fm. Optional; explains when it is not configured.",
                {},
                [],
            ),
            tool(
                "music_stats",
                "The owner's top artists, tracks or albums on Last.fm over a period. Optional.",
                {
                    "kind": {"type": "string", "enum": ["artists", "tracks", "albums"], "description": "Default artists."},
                    "period": {"type": "string", "enum": ["7day", "1month", "3month", "6month", "12month", "overall"], "description": "Default 7day."},
                    "limit": {"type": "integer", "description": "How many, 1-20. Default 10."},
                },
                [],
            ),
            tool(
                "on_this_day",
                "What happened on this date in history, from Wikipedia's on-this-day feed.",
                {
                    "date": {"type": "string", "description": "Optional MM-DD; defaults to today."},
                },
                [],
            ),
            tool(
                "mcp_list",
                "List the owner's connected MCP servers and their tools. Use before mcp_call to find the exact server and tool name.",
                {
                    "server": {"type": "string", "description": "Optional MCP server name."},
                },
                [],
            ),
            tool(
                "mcp_call",
                "Call a tool on a connected MCP server. Read-only tools run directly; mutating tools ask for approval. "
                "Use mcp_list first to get the exact names.",
                {
                    "server": {"type": "string", "description": "MCP server name."},
                    "tool": {"type": "string", "description": "Tool name from mcp_list."},
                    "arguments": {
                        "type": "object",
                        "description": "Tool arguments, matching the MCP tool's input schema.",
                    },
                },
                ["server", "tool"],
            ),
            tool(
                "skill_search",
                "Search the workspace playbooks for a procedure that matches the task (github, sandbox, deploy, media). "
                "Load one with skill_read before acting. The playbooks are not in this prompt.",
                {
                    "query": {"type": "string", "description": "The task or topic, in a few words."},
                    "limit": {"type": "integer", "description": "How many matches, 1-10. Default 3."},
                },
                ["query"],
            ),
            tool(
                "skill_read",
                "Read one workspace playbook by name after skill_search. Use its steps instead of guessing.",
                {
                    "name": {"type": "string", "description": "Skill name, e.g. github, sandbox, deploy, media."},
                },
                ["name"],
            ),
            tool(
                "list_snippets",
                "List the workspace's canned replies (`?name`). Use when someone asks what shortcuts or macros exist.",
                {
                    "query": {"type": "string", "description": "Optional filter on name or body."},
                },
                [],
            ),
            tool(
                "get_snippet",
                "Read a canned reply by name and count it as used. Use it when a `?name` or a standard reply fits the question.",
                {
                    "name": {"type": "string", "description": "Snippet name without the question mark."},
                },
                ["name"],
            ),
            tool(
                "faq_lookup",
                "Search the workspace FAQ for question/answer entries relevant to a query. Use it before saying a policy or process is unknown.",
                {
                    "query": {"type": "string", "description": "What the person is asking about."},
                    "limit": {"type": "integer", "description": "How many entries, 1-10. Default 5."},
                },
                ["query"],
            ),
            tool(
                "canvas_read",
                "Read a Slack canvas by id and return its plain text. Use canvas_list or canvas_sections to find the id/section first.",
                {
                    "canvas_id": {"type": "string", "description": "Canvas/file id, like F0123ABCD."},
                },
                ["canvas_id"],
            ),
            tool(
                "canvas_list",
                "List Slack canvases, optionally in one channel.",
                {
                    "channel": {"type": "string", "description": "Channel id or #name. Omit for all visible canvases."},
                    "limit": {"type": "integer", "description": "How many to return, 1-100. Default 30."},
                },
                [],
            ),
            tool(
                "canvas_create",
                "Create a standalone Slack canvas, optionally shared into a channel, or create a channel's Canvas tab. "
                "Canvas mentions use ![](@U123) and ![](#C123), not <@U123>.",
                {
                    "mode": {"type": "string", "enum": ["standalone", "channel"], "description": "standalone (default) or the channel Canvas tab."},
                    "title": {"type": "string", "description": "Canvas title."},
                    "markdown": {"type": "string", "description": "Initial content as markdown."},
                    "channel": {"type": "string", "description": "Channel id or #name to share into / create the tab in."},
                },
                [],
            ),
            tool(
                "canvas_edit",
                "Edit a Slack canvas with ordered changes: insert at start/end/before/after a section, replace, or delete. "
                "Use canvas_sections first to find section ids. This asks for approval.",
                {
                    "canvas_id": {"type": "string", "description": "Canvas/file id."},
                    "changes": {
                        "type": "array",
                        "description": "Ordered change objects, each with operation and document_content or section_id.",
                        "items": {"type": "object"},
                    },
                },
                ["canvas_id", "changes"],
            ),
            tool(
                "canvas_sections",
                "Find section ids in a Slack canvas by heading type and/or contained text. Use before canvas_edit.",
                {
                    "canvas_id": {"type": "string", "description": "Canvas/file id."},
                    "section_types": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["any_header", "h1", "h2", "h3"]},
                        "description": "Heading types to match.",
                    },
                    "contains_text": {"type": "string", "description": "Text to look for."},
                },
                ["canvas_id"],
            ),
            tool(
                "delegate",
                "Hand a multi-step research or codebase question to a separate read-only helper. "
                "Use it when the task needs more than two or three lookups and the result would "
                "otherwise fill this conversation. It returns a compact brief, not the transcript.",
                {
                    "kind": {
                        "type": "string",
                        "enum": ["research", "explore"],
                        "description": "research = Slack and web reads; explore = local code and GitHub reads.",
                    },
                    "task": {
                        "type": "string",
                        "description": "A self-contained brief: what to find out and what the answer should include.",
                    },
                },
                ["kind", "task"],
            ),
            tool(
                "submit_feedback",
                "Record feedback about chicen nugget itself: a bug, praise, or a suggestion. "
                "Use this when someone says the bot is broken or wrong, praises something, or asks "
                "for a change. Write a self-contained report: what they were doing, what happened, "
                "and what they expected. Do not use it instead of answering.",
                {
                    "kind": {
                        "type": "string",
                        "enum": ["bug", "praise", "suggestion", "other"],
                        "description": "bug for misbehaviour, suggestion for a change, praise for something that worked, other when none fit.",
                    },
                    "body": {
                        "type": "string",
                        "description": "The report in a few clear sentences.",
                    },
                },
                ["kind", "body"],
            ),
            tool(
                "message_stats",
                "Count how many Slack messages the owner sent on a day (total only, never message text) "
                "and their recent daily average. Owner/private only. Use for 'how many messages did I send', "
                "'am I chatty today', or 'what's my average'.",
                {
                    "day": {
                        "type": "string",
                        "description": "today (default), yesterday, or YYYY-MM-DD.",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Average window in days, 1-60. Default 14.",
                    },
                },
                [],
            ),
            tool(
                "find_tools",
                "Load extra tools for this turn. The tool list is lazy: only everyday tools are visible. "
                "Search by what you want to do (for example 'github merge', 'browser', 'google calendar', "
                "'run a command', 'make a chart') and the matching schemas become callable immediately. "
                "Call this before saying a capability is missing.",
                {
                    "query": {
                        "type": "string",
                        "description": "What you want to do, in a few words.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum tools to load, 1-5. Default 3.",
                    },
                },
                ["query"],
            ),
            tool(
                "get_weather",
                "Current weather and a short daily forecast for a place. Uses open-meteo, no key needed.",
                {
                    "location": {"type": "string", "description": "City or place name. Omit to use the configured default."},
                    "days": {"type": "integer", "description": "Forecast days, 1-7. Default 3."},
                },
                [],
            ),
            tool(
                "roll_dice",
                "Roll dice in standard notation: d20, 2d6+3, 4d8-1, coin.",
                {"notation": {"type": "string", "description": "Dice notation."}},
                ["notation"],
            ),
            tool(
                "remind",
                "Set a one-off or recurring reminder. Only the owner/admin can target a channel.",
                {
                    "when": {
                        "type": "string",
                        "description": "When, e.g. '10m', 'tomorrow 09:00', 'daily 08:30', 'weekly mon 18:00', 'in 2h'.",
                    },
                    "text": {"type": "string", "description": "What to remind about."},
                    "target": {
                        "type": "string",
                        "description": "'dm' (default), 'here', a channel id like C123, or #channel-name.",
                    },
                },
                ["when", "text"],
            ),
            tool(
                "timer",
                "Set a countdown timer in the owner's DMs. Use for 'timer for 10 minutes', 'remind me in 20m', or pomodoro-style short timers.",
                {
                    "duration": {
                        "type": "string",
                        "description": "Countdown length, e.g. '10m', '90s', '2h'.",
                    },
                    "label": {
                        "type": "string",
                        "description": "What the timer is for. Default 'timer'.",
                    },
                },
                ["duration"],
            ),
            tool(
                "alarm",
                "Set a daily or weekly alarm in the owner's DMs. Use for 'wake me at 07:30', 'every day at 9', or 'mondays at 18:00'.",
                {
                    "time": {
                        "type": "string",
                        "description": "Clock time in HH:MM, e.g. '07:30' or '18:00'.",
                    },
                    "repeat": {
                        "type": "string",
                        "enum": ["daily", "weekly"],
                        "description": "Repeat daily or weekly. Default daily.",
                    },
                    "day": {
                        "type": "string",
                        "description": "For weekly alarms: mon, tue, wed, thu, fri, sat, sun.",
                    },
                    "label": {
                        "type": "string",
                        "description": "What the alarm is for. Default 'alarm'.",
                    },
                },
                ["time"],
            ),
            tool(
                "list_reminders",
                "List active reminders. Owner/admin only.",
                {"all": {"type": "boolean", "description": "List every user's reminders instead of just yours."}},
                [],
            ),
            tool(
                "cancel_reminder",
                "Cancel an active reminder by id. Owner/admin, or the person who created it.",
                {"id": {"type": "integer", "description": "Reminder id."}},
                ["id"],
            ),
            tool(
                "search_slack",
                "Search Slack messages and files across the workspace. Uses the connected user session for full workspace search and falls back to a recent-history scan of the given channel, then local conversation history. Owner/admin only.",
                {
                    "query": {"type": "string", "description": "Slack search query, supports in:#channel, from:@user, before:, after:, etc."},
                    "count": {"type": "integer", "description": "Max results, 1-20."},
                    "channel": {
                        "type": "string",
                        "description": "Optional channel id or #name. When workspace search comes back empty, this channel's recent messages are scanned for the query.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["messages", "files", "all"],
                        "description": "What to search: 'messages' (default), 'files', or 'all'.",
                    },
                },
                ["query"],
            ),
            tool(
                "lookup_user",
                "Find a Slack user by id, name, display name or email. Returns real ids for mentions and their profile picture (pfp/avatar) link. Use fetch_user_avatar to post the picture itself, or (owner/admin) generate_image with reference_images to edit a pfp.",
                {"query": {"type": "string", "description": "User id, name, display name or email."}},
                ["query"],
            ),
            tool(
                "fetch_user_avatar",
                "Fetch a Slack user's profile picture (pfp/avatar), post it in this conversation, and mark the request with a checkmark. Accepts a user id, @mention, name, display name, or 'me'/'owner'. To edit or add something to a profile picture, use generate_image with reference_images instead. Owner/admin only.",
                {
                    "query": {
                        "type": "string",
                        "description": "User id, @mention, name, display name, or 'me'/'owner'.",
                    }
                },
                ["query"],
            ),
            tool(
                "lookup_channel",
                "Find a Slack channel by id or name. Returns the real channel id for mentions.",
                {"query": {"type": "string", "description": "Channel id, #name, or name."}},
                ["query"],
            ),
            tool(
                "get_channel_history",
                "Read recent messages from a Slack channel to catch up or answer questions. Owner/admin only.",
                {
                    "channel": {"type": "string", "description": "Channel id, #name, or 'here'."},
                    "limit": {"type": "integer", "description": "How many messages, 1-100. Default 30."},
                },
                ["channel"],
            ),
            tool(
                "manage_channel",
                "List, inspect, join, leave, create, rename, archive/unarchive, list members, invite or remove people, set topic/purpose, or pin/unpin messages in Slack channels. Owner/admin only. Invite and kick join a public channel first when the acting account is not already in it. Joining, leaving, kicking, archiving and renaming are public actions, so confirm with the owner first.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "info",
                            "join",
                            "leave",
                            "members",
                            "create",
                            "rename",
                            "archive",
                            "unarchive",
                            "set_topic",
                            "set_purpose",
                            "invite",
                            "kick",
                            "pin",
                            "unpin",
                        ],
                        "description": "Action to perform.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id or #name. Required for everything except 'list'.",
                    },
                    "topic": {
                        "type": "string",
                        "description": "For action='set_topic': new channel topic.",
                    },
                    "purpose": {
                        "type": "string",
                        "description": "For action='set_purpose': new channel purpose.",
                    },
                    "name": {
                        "type": "string",
                        "description": "For action='rename': new channel name (lowercase letters, numbers, - or _).",
                    },
                    "user": {
                        "type": "string",
                        "description": "For invite/kick: user id, @name, display name or email.",
                    },
                    "timestamp": {
                        "type": "string",
                        "description": "For pin/unpin: message timestamp.",
                    },
                    "as": {
                        "type": "string",
                        "enum": ["bot", "boi"],
                        "description": "Which identity should join, leave, invite or kick. Default 'bot'.",
                    },
                    "private": {
                        "type": "boolean",
                        "description": "For create: make a private channel. Default false.",
                    },
                },
                ["action"],
            ),
            tool(
                "send_dm",
                "Send a direct message as Boi (delivered by the bot app), or under the owner's name and avatar when as_user is true. Owner/admin only.",
                {
                    "user": {"type": "string", "description": "User id, @name, display name, or email."},
                    "text": {"type": "string", "description": "Message text (Slack mrkdwn)."},
                    "as_user": {
                        "type": "boolean",
                        "description": "Post under the owner's display name and profile picture (Slack chat:write.customize), with a small 'Sent by @assistant' signature. It stays a bot message with the app badge. If the owner configured their own user token, it posts natively instead. Only use when the owner explicitly asked or gave permission to post in their name. Default false (bot app).",
                    },
                    "signature": {
                        "type": "boolean",
                        "description": "Append the small 'Sent by @assistant' line when as_user is true. Default true. Set false only when the owner explicitly asked to post without the signature.",
                    },
                },
                ["user", "text"],
            ),
            tool(
                "dm_handoff",
                "Move the current request into a private place where DM-only tools (sandbox, github_write, browser, api_request, integrations) work. Use this instead of telling someone to re-ask in a DM: it posts the request into their DM (or the owner control channel with target='control') and starts working on it there, so nothing has to be retyped. Replies and follow-ups continue in that thread. Owner/admin only; target 'control' is owner only.",
                {
                    "request": {
                        "type": "string",
                        "description": "The user's request verbatim, enough to act on without the channel context.",
                    },
                    "target": {
                        "type": "string",
                        "enum": ["dm", "control"],
                        "description": "Where to hand off: their DM with the bot app (default) or the private control channel.",
                    },
                },
                ["request"],
            ),
            tool(
                "nugget_fact",
                "Return a random chicken nugget fact. Use for fun nugget trivia.",
                {},
                [],
            ),
            tool(
                "magic_8ball",
                "Consult the magic 8-ball and return its answer to a yes/no question. Use when someone asks you to ask the 8-ball.",
                {"question": {"type": "string", "description": "The yes/no question."}},
                ["question"],
            ),
            tool(
                "remember",
                "Save a durable note or rule in markdown memory and database. Owner/admin only.",
                {
                    "text": {"type": "string", "description": "The fact, rule, or note to store."},
                    "topic": {
                        "type": "string",
                        "description": "Optional category or file name (e.g. 'rules', 'projects', 'people'). Defaults to 'general'.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional 1-line summary of what this topic note covers (used for the memory index).",
                    },
                },
                ["text"],
            ),
            tool(
                "recall",
                "Search your markdown memory notes and conversation history. Owner/admin only.",
                {
                    "query": {
                        "type": "string",
                        "description": "What to search for across notes and history. Omit to list the notes index and recent notes.",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Optional specific topic/note file to read in full (e.g. 'rules', 'general').",
                    },
                },
                [],
            ),
            tool(
                "search_memory",
                "Semantic search over stored conversation turns. Use this to recall decisions or details older than the current history. Owner/admin only.",
                {
                    "query": {
                        "type": "string",
                        "description": "What to remember or search for.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max matches, 1-20. Default 8.",
                    },
                },
                ["query"],
            ),
            tool(
                "forget",
                "Delete stored memory: notes/rules, the last N turns in this chat, or stored turns and notes matching a query. Owner/admin only. This clears the bot's stored memory, not Slack's copy of the messages.",
                {
                    "note_id": {
                        "type": "integer",
                        "description": "Optional note ID to delete (from active memory or recall).",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Optional number of most recent stored turns to delete from the current conversation (1-200). Use for 'forget the last 10 messages'.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional text to search and delete from notes and stored conversation turns. Use for 'forget everything about X'.",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["chat", "all"],
                        "description": "Where a query deletes turns: 'chat' (default, this conversation) or 'all' (every saved conversation). Only use 'all' when the person explicitly says across all chats/everywhere.",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Optional topic markdown file to delete/clear from notes/ (e.g. 'rules', 'general').",
                    },
                },
                [],
            ),
            tool(
                "post_message",
                "Post a message to a Slack channel as Boi (delivered by the bot app), or under the owner's name and avatar when as_user is true. Owner/admin only.",
                {
                    "channel": {"type": "string", "description": "Channel id, #name, or 'here'."},
                    "text": {"type": "string", "description": "Message text (Slack mrkdwn)."},
                    "as_user": {
                        "type": "boolean",
                        "description": "Post under the owner's display name and profile picture (Slack chat:write.customize), with a small 'Sent by @assistant' signature. It stays a bot message with the app badge. If the owner configured their own user token, it posts natively instead. Only use when the owner explicitly asked or gave permission to post in their name. Default false (bot app).",
                    },
                    "signature": {
                        "type": "boolean",
                        "description": "Append the small 'Sent by @assistant' line when as_user is true. Default true. Set false only when the owner explicitly asked to post without the signature.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional parent message timestamp to reply inside a thread.",
                    },
                },
                ["channel", "text"],
            ),
            tool(
                "spawn_group_button",
                "Spawn a button message in a channel (root/top-level by default) that adds or removes the person who clicks it from a Slack ping group (usergroup), e.g. 'spawn a button here to join @slack-ping-group'. Keep the original message usable by everyone; clicks reply privately. Owner/admin only. This asks for approval.",
                {
                    "group": {
                        "type": "string",
                        "description": "Ping group name, @handle, mention, or S id. Omit to use the configured ping group (or the only one).",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text shown above the buttons.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["join", "leave", "panel"],
                        "description": "join (default), leave, or panel (both join and leave buttons).",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                [],
            ),
            tool(
                "spawn_raffle",
                "Spawn a raffle button message in a channel (root/top-level by default): people press to enter/leave, the message shows live entries, and the creator/admin can press pick winner to draw a random winner. e.g. 'spawn a raffle here for a sticker giveaway'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "What the raffle is for."},
                    "description": {"type": "string", "description": "Optional details shown under the title."},
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title"],
            ),
            tool(
                "spawn_counter",
                "Spawn a live counter button message in a channel (root/top-level by default): anyone can press to add 1, the count updates live (with an optional goal and progress bar), and the creator/admin can reset it. e.g. 'spawn a counter here for how many people are coming'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "What the counter is counting."},
                    "description": {"type": "string", "description": "Optional details shown under the title."},
                    "goal": {"type": "integer", "description": "Optional goal count (1-1000000)."},
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title"],
            ),
            tool(
                "spawn_suggestion_box",
                "Spawn an anonymous suggestion box button: people press it and submit a suggestion in a modal, and the submission is posted anonymously (no name/mention, user id not stored) to a destination channel. e.g. 'spawn an anonymous suggestion box here'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "Optional form/suggestion title (default 'Suggestion box')."},
                    "prompt": {"type": "string", "description": "Optional field label shown in the modal (default 'Your suggestion')."},
                    "description": {"type": "string", "description": "Optional intro text shown inside the modal."},
                    "label": {"type": "string", "description": "Optional button label (default 'send anonymous suggestion')."},
                    "text": {"type": "string", "description": "Optional message text shown above the button."},
                    "destination_channel": {
                        "type": "string",
                        "description": "Where anonymous suggestions are posted (channel id or #name; default the channel where the button is posted).",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                [],
            ),
            tool(
                "spawn_form_button",
                "Spawn a button that opens a Slack modal form (1-5 short/long text fields). Submissions are saved in SQLite and posted to a destination channel (default the current channel). e.g. 'spawn a button here that opens a feedback form'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "Form title (message and modal title)."},
                    "fields": {
                        "type": "array",
                        "description": "1-5 form fields.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "Field label."},
                                "type": {"type": "string", "enum": ["short", "long"], "description": "short (single line, default) or long (multiline)."},
                                "required": {"type": "boolean", "description": "Required? Default true."},
                                "placeholder": {"type": "string", "description": "Optional placeholder hint."},
                            },
                            "required": ["label"],
                        },
                    },
                    "label": {"type": "string", "description": "Optional button label (default 'open form')."},
                    "description": {"type": "string", "description": "Optional intro text shown inside the modal."},
                    "text": {"type": "string", "description": "Optional message text shown above the button."},
                    "destination_channel": {
                        "type": "string",
                        "description": "Where submissions are posted (channel id or #name; default the channel where the button is posted).",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title", "fields"],
            ),
            tool(
                "spawn_claim_button",
                "Spawn a single-person task claim button in a channel (root/top-level by default): someone presses it to claim the task, the message shows who claimed it, and pressing again releases it (others can't steal it while claimed). e.g. 'spawn a button to claim the slides task'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "Task or responsibility to claim."},
                    "description": {"type": "string", "description": "Optional details shown under the title."},
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title"],
            ),
            tool(
                "spawn_shift_board",
                "Spawn a shift/slot claim board in a channel (root/top-level by default): multiple labeled slots each with a capacity, people claim a slot with a button and the message updates live with who is on each slot; claiming another slot moves them, and a leave button releases it. e.g. 'spawn a signup for setup (2 people) and cleanup (3 people)'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "Title for the shift board."},
                    "description": {"type": "string", "description": "Optional details shown under the title."},
                    "slots": {
                        "type": "array",
                        "description": "1-10 slots, each with a label and optional capacity (default 1).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "Slot label, e.g. Setup."},
                                "capacity": {"type": "integer", "description": "How many people fit in this slot (1-20, default 1)."},
                            },
                            "required": ["label"],
                        },
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title", "slots"],
            ),
            tool(
                "spawn_signup",
                "Spawn a sign-up / RSVP button message in a channel (root/top-level by default): people click to join, the message updates live with who signed up, optional capacity caps spots, and anyone can leave. e.g. 'spawn a button here to sign up for game night'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "What people are signing up for."},
                    "description": {
                        "type": "string",
                        "description": "Optional extra details shown under the title.",
                    },
                    "capacity": {
                        "type": "integer",
                        "description": "Optional max number of signups (1-1000).",
                    },
                    "waitlist": {
                        "type": "boolean",
                        "description": "With capacity, allow people to join a waitlist when full and auto-promote the first waitlisted when someone leaves. Default false.",
                    },
                    "closes_at": {
                        "type": "string",
                        "description": "Optional deadline, e.g. 'in 24h' or 'tomorrow 09:00'. The signup closes itself (and updates its message) at that time.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title"],
            ),
            tool(
                "spawn_reminder_button",
                "Spawn a button that sets a private DM reminder for whoever presses it, e.g. 'spawn a button here that reminds people to submit the form in 24h'. The when value is parsed when clicked (e.g. 'in 24h', 'tomorrow 09:00'). Owner/admin only. This asks for approval.",
                {
                    "reminder": {
                        "type": "string",
                        "description": "Reminder text sent in the DM (max 1000 chars).",
                    },
                    "when": {
                        "type": "string",
                        "description": "Delay/time from the click, e.g. 'in 24h', 'in 2h', 'tomorrow 09:00'.",
                    },
                    "label": {
                        "type": "string",
                        "description": "Optional button label (default 'remind me').",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text shown above the button.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["reminder", "when"],
            ),
            tool(
                "manage_scheduled_messages",
                "Schedule a Slack message to post later, list scheduled messages, or cancel one. e.g. 'schedule a message in #general tomorrow 09:00 saying standup time'. Owner/admin only; schedule/cancel ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["schedule", "list", "cancel"],
                        "description": "Action to perform.",
                    },
                    "when": {"type": "string", "description": "When to post for schedule, e.g. 'tomorrow 09:00' or 'in 2h'."},
                    "text": {"type": "string", "description": "Message text for schedule (Slack mrkdwn, max 3900 chars)."},
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel for schedule).",
                    },
                    "thread_ts": {"type": "string", "description": "Optional thread parent timestamp for schedule/list filtering."},
                    "scheduled_id": {"type": "string", "description": "Scheduled message id for cancel."},
                },
                ["action"],
            ),
            tool(
                "manage_scheduled_tasks",
                "List, pause, resume, or remove scheduled AI tasks created with schedule_task or `/nugget aitask`. Owner only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "pause", "resume", "remove"],
                        "description": "Action to perform.",
                    },
                    "task_id": {"type": "integer", "description": "Scheduled task id for pause/resume/remove."},
                },
                ["action"],
            ),
            tool(
                "manage_bans",
                "List active bot bans, ban someone (optional duration like 7d/12h or perm, and reason), or unban them. Owner/admin only; add/remove ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "remove"],
                        "description": "Action to perform.",
                    },
                    "user": {
                        "type": "string",
                        "description": "User id, @name, display name, or email for add/remove.",
                    },
                    "duration": {
                        "type": "string",
                        "description": "Optional ban duration for add, e.g. 90m, 12h, 7d, or perm (default permanent).",
                    },
                    "reason": {"type": "string", "description": "Optional ban reason for add."},
                },
                ["action"],
            ),
            tool(
                "manage_anchors",
                "Manage pinned channel guide anchors: list/status, list pending proposals, propose a new anchor text (goes live after the configured admin approvals), approve/deny a pending proposal, turn an anchor on/off, repost it, or remove it. Owner/admin only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "proposals", "propose", "approve", "deny", "on", "off", "repost", "remove"],
                        "description": "Action to perform.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel for propose/on/off/repost/remove).",
                    },
                    "text": {"type": "string", "description": "Anchor guide text for propose (max 3000 chars)."},
                    "proposal_id": {"type": "integer", "description": "Proposal id for approve/deny."},
                },
                ["action"],
            ),
            tool(
                "manage_help_channels",
                "Configure help channels for the asker-triggered AI first pass: list, enable a channel in ask or suggest mode, or disable it. e.g. 'make #help a help channel' / 'turn off suggest mode in #help'. Owner/admin only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "remove"],
                        "description": "Action to perform.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel for add/remove).",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["ask", "suggest"],
                        "description": "First-pass mode for add: 'ask' (offer button) or 'suggest' (private FAQ hint). Default ask.",
                    },
                },
                ["action"],
            ),
            tool(
                "manage_faq",
                "Manage the workspace FAQ entries used by help channels and faq_lookup: list/search, add, update, remove, clear, or import entries from a Slack canvas. e.g. 'add this to the FAQ: how do I ... | ...'. Owner/admin only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "search", "add", "update", "remove", "clear", "import_canvas"],
                        "description": "Action to perform.",
                    },
                    "question": {"type": "string", "description": "Question for add, or optional new question for update."},
                    "answer": {"type": "string", "description": "Answer for add, or optional new answer for update."},
                    "entry_id": {"type": "integer", "description": "FAQ entry id for update/remove."},
                    "query": {"type": "string", "description": "Search/filter text for list/search."},
                    "canvas_id": {"type": "string", "description": "Canvas id for import_canvas."},
                },
                ["action"],
            ),
            tool(
                "manage_snippet",
                "Manage workspace snippets (canned `?name` replies): list, add or update one, or remove one. e.g. 'add a snippet called rules that replies ...'. Body supports the user and channel placeholders. Owner/admin only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "remove"],
                        "description": "Action to perform.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Snippet name without the question mark, e.g. rules.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Reply body for add. Max 3000 chars; supports {user} and {channel} placeholders.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional filter for list on name/body.",
                    },
                },
                ["action"],
            ),
            tool(
                "manage_bookmarks",
                "Manage channel bookmarks: list, add a link bookmark to a channel, edit one by id/title, or remove one. e.g. 'add a bookmark here for the handbook' or 'rename that bookmark'. Owner/admin only; changes ask for approval and the app needs the bookmarks scopes (reinstall after adding them).",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "edit", "remove"],
                        "description": "Action to perform.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "title": {"type": "string", "description": "Bookmark title for add or edit."},
                    "link": {"type": "string", "description": "http(s) URL for add or edit."},
                    "emoji": {
                        "type": "string",
                        "description": "Optional emoji shortcode for add or edit, e.g. :link: or :books:.",
                    },
                    "bookmark_id": {
                        "type": "string",
                        "description": "Bookmark id (or exact title) to edit or remove.",
                    },
                },
                ["action"],
            ),
            tool(
                "spawn_invite_button",
                "Spawn a button that adds whoever presses it to a target Slack channel (great for private channels), e.g. 'spawn a button here that adds people to #vip'. Owner/admin only. This asks for approval.",
                {
                    "target_channel": {
                        "type": "string",
                        "description": "The channel people get added to when they press the button (#name or id).",
                    },
                    "label": {
                        "type": "string",
                        "description": "Optional button label (default 'join #channel').",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text shown above the button.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Where to post the button: channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["target_channel"],
            ),
            tool(
                "spawn_access_button",
                "Spawn a tier-2 access request button/panel in a channel (root/top-level by default). Pressing it opens the access request modal. e.g. 'spawn a button here to request tier 2 access'. Owner/admin only; requires tier 2 access to be configured. This asks for approval.",
                {
                    "text": {
                        "type": "string",
                        "description": "Optional message text above the request button.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                [],
            ),
            tool(
                "spawn_info_button",
                "Spawn a button that privately DMs the person who presses it a block of text, e.g. 'spawn a button here that DMs people the rules'. If the info lives in a snippet, read it first with get_snippet and pass its body here so the exact text is approved. Optional text above the button. Owner/admin only. This asks for approval.",
                {
                    "label": {"type": "string", "description": "Short button label, e.g. 'DM me the rules'."},
                    "body": {
                        "type": "string",
                        "description": "Exact text to DM when pressed (max 4000 chars). Supports the user and channel placeholders.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text shown above the button.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["label", "body"],
            ),
            tool(
                "spawn_link_button",
                "Spawn a message with a link button that opens an https URL, e.g. 'spawn a button here that opens the handbook'. Optionally includes text above the button. Owner/admin only. This asks for approval.",
                {
                    "url": {"type": "string", "description": "https URL the button opens."},
                    "label": {
                        "type": "string",
                        "description": "Short button label, e.g. 'open the handbook'.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text shown above the button.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["url", "label"],
            ),
            tool(
                "spawn_checkin",
                "Spawn an acknowledgement / check-in button message in a channel (root/top-level by default): people press it to mark themselves present or done, pressing again undoes it, and the message updates live with who checked in. e.g. 'spawn a button here for everyone to check in when they finish'. Owner/admin only. This asks for approval.",
                {
                    "title": {"type": "string", "description": "What people are checking in for."},
                    "description": {
                        "type": "string",
                        "description": "Optional extra details shown under the title.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["title"],
            ),
            tool(
                "manage_usergroups",
                "Manage Slack ping groups (usergroups): list, show members, create, update/rename, add or remove a member, enable a disabled group, or delete/disable a group. Use after 'spawn_group_button' if someone asks for a new ping group or to change who is in one. Owner/admin only; changes ask for approval.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "members",
                            "create",
                            "update",
                            "enable",
                            "add_member",
                            "remove_member",
                            "delete",
                        ],
                        "description": "Action to perform.",
                    },
                    "group": {
                        "type": "string",
                        "description": "Ping group name, @handle, mention, or S id. Required except for list/create.",
                    },
                    "name": {"type": "string", "description": "Display name for create/update."},
                    "handle": {
                        "type": "string",
                        "description": "Optional @handle for create/update, e.g. @events.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional description for create/update.",
                    },
                    "user": {
                        "type": "string",
                        "description": "User id, @name, display name, or email for add_member/remove_member.",
                    },
                },
                ["action"],
            ),
            tool(
                "spawn_role_picker",
                "Spawn a message with one button per Slack ping group (usergroup) so people can toggle multiple roles on/off with private click replies. e.g. 'spawn role buttons here for @events and @design'. Owner/admin only. This asks for approval.",
                {
                    "groups": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ping group names, @handles, mentions, or ids (1-10).",
                    },
                    "text": {
                        "type": "string",
                        "description": "Optional message text above the role buttons.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["groups"],
            ),
            tool(
                "spawn_poll",
                "Spawn a button poll in a channel (root/top-level by default) that anyone can vote on and change their vote. e.g. 'spawn a poll here: pizza or tacos?'. Owner/admin only. This asks for approval.",
                {
                    "question": {"type": "string", "description": "Poll question."},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2-10 answer options.",
                    },
                    "public": {
                        "type": "boolean",
                        "description": "Show who voted for each option under the tally. Default false (private: only counts are shown).",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Channel id, #name, or 'here' (default: this channel).",
                    },
                    "thread": {
                        "type": "boolean",
                        "description": "Reply in the current thread instead of posting at the channel root. Default false.",
                    },
                    "thread_ts": {
                        "type": "string",
                        "description": "Optional explicit parent message timestamp.",
                    },
                },
                ["question", "options"],
            ),
            tool(
                "slack_status",
                "View, set, or clear Slack custom status text, emoji, and expiration for the user assistant. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["get", "set", "clear"],
                        "description": "Action: 'get' (view current status), 'set' (update status), or 'clear' (remove status).",
                    },
                    "text": {"type": "string", "description": "Status text to set."},
                    "emoji": {
                        "type": "string",
                        "description": "Status emoji code (e.g. ':speech_balloon:', ':calendar:', ':coffee:').",
                    },
                    "minutes": {
                        "type": "integer",
                        "description": "Optional expiration duration in minutes from now.",
                    },
                },
                ["action"],
            ),
            tool(
                "slack_dnd",
                "Check DND (Do Not Disturb) snooze status, or snooze/end notification snooze for the user assistant. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["info", "snooze", "end"],
                        "description": "Action: 'info' (check status), 'snooze' (snooze notifications), or 'end' (turn off snooze).",
                    },
                    "minutes": {
                        "type": "integer",
                        "description": "Number of minutes to snooze notifications (required for action='snooze').",
                    },
                },
                ["action"],
            ),
            tool(
                "slack_react",
                "Add or remove an emoji reaction on a Slack message as the bot app or user assistant. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["add", "remove"], "description": "Action: 'add' or 'remove'."},
                    "channel": {"type": "string", "description": "Channel id, #name, or link."},
                    "timestamp": {"type": "string", "description": "Message timestamp to react to."},
                    "emoji": {"type": "string", "description": "Emoji name without colons (e.g. 'eyes', 'thumbsup', 'white_check_mark')."},
                    "as_user": {"type": "boolean", "description": "React as personal user account (Boi) instead of bot app. Default false."},
                },
                ["channel", "timestamp", "emoji"],
            ),
            tool(
                "slack_activity",
                "Check recent Slack activity: mentions, unread DMs, or discussions directed at you. Owner/admin only.",
                {
                    "query": {"type": "string", "description": "Optional search filter. Defaults to messages mentioning you."},
                    "limit": {"type": "integer", "description": "Max results to return (1-20, default 10)."},
                },
                [],
            ),
            tool(
                "google_calendar",
                "Google Calendar: list or search events, list calendars, create/update/delete events (with recurrence, reminders, attendees and Google Meet), RSVP, check free/busy, or find a free slot. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["list", "search", "create", "update", "delete", "freebusy", "find_slot", "calendars", "rsvp"], "description": "Action: 'list' (agenda), 'search', 'create', 'update', 'delete', 'freebusy', 'find_slot', 'calendars', or 'rsvp'."},
                    "query": {"type": "string", "description": "Search term for events."},
                    "days": {"type": "integer", "description": "Days ahead to list, check free/busy, or search for a slot (default 7)."},
                    "summary": {"type": "string", "description": "Title/summary for a new or updated event."},
                    "start_time": {"type": "string", "description": "Start time in ISO format or relative (e.g. '2026-11-12T14:00:00' or 'tomorrow 3pm')."},
                    "end_time": {"type": "string", "description": "End time in ISO format or relative (e.g. '2026-11-12T15:00:00' or '1 hour')."},
                    "description": {"type": "string", "description": "Optional event description."},
                    "location": {"type": "string", "description": "Optional event location."},
                    "event_id": {"type": "string", "description": "Event id for update, delete, or rsvp."},
                    "attendees": {"type": "array", "items": {"type": "string"}, "description": "Optional email addresses to invite."},
                    "calendar_id": {"type": "string", "description": "Calendar id from action='calendars' (default primary)."},
                    "recurrence": {"type": "array", "items": {"type": "string"}, "description": "RRULE strings for a recurring event, e.g. ['RRULE:FREQ=WEEKLY;COUNT=10']."},
                    "reminders": {"type": "array", "items": {"type": "integer"}, "description": "Popup reminder offsets in minutes before the event, e.g. [10, 60]."},
                    "meet": {"type": "boolean", "description": "Create a Google Meet link for action='create'."},
                    "response": {"type": "string", "enum": ["accepted", "declined", "tentative"], "description": "RSVP answer for action='rsvp'."},
                    "duration": {"type": "integer", "description": "Slot length in minutes for action='find_slot' (default 30)."},
                    "start_hour": {"type": "integer", "description": "Earliest hour for find_slot (default 9)."},
                    "end_hour": {"type": "integer", "description": "Latest hour for find_slot (default 18)."},
                },
                ["action"],
            ),
            tool(
                "gmail",
                "Gmail: search or read mail, send or reply, save drafts, list/add/remove labels, star, archive, mark read, or save an attachment into a sandbox workspace. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["list", "read", "search", "send", "reply", "draft", "labels", "label", "star", "unstar", "archive", "mark_read", "mark_unread", "trash", "untrash", "delete", "move", "attachment"], "description": "Action: 'list', 'search', 'read', 'send', 'reply', 'draft', 'labels' (list all), 'label' (add/remove one), 'star', 'unstar', 'archive', 'mark_read', 'mark_unread', 'trash', 'untrash', 'delete' (permanent), 'move' (to a label), or 'attachment'."},
                    "query": {"type": "string", "description": "Search query (e.g. 'is:unread', 'from:alice', or keywords)."},
                    "message_id": {"type": "string", "description": "Message ID for read/reply/draft/label/star/archive/attachment."},
                    "message_ids": {"type": "array", "items": {"type": "string"}, "description": "Multiple message IDs for batch archive/trash/delete/label/star/move actions."},
                    "to": {"type": "string", "description": "Recipient email address for send/draft."},
                    "subject": {"type": "string", "description": "Email subject for send/draft."},
                    "body": {"type": "string", "description": "Email body for send/reply/draft."},
                    "label": {"type": "string", "description": "Label name or id for action='label' (e.g. 'important', 'work')."},
                    "apply": {"type": "string", "enum": ["add", "remove"], "description": "Whether action='label' adds or removes the label (default add)."},
                    "attachment_id": {"type": "string", "description": "Attachment id from read, for action='attachment'."},
                    "filename": {"type": "string", "description": "Filename (or part of it) for action='attachment'."},
                    "workspace": {"type": "string", "description": "Sandbox workspace name for action='attachment'."},
                    "path": {"type": "string", "description": "Optional sandbox path for the saved attachment (defaults to its filename)."},
                    "limit": {"type": "integer", "description": "Max messages to list (default 5)."},
                },
                ["action"],
            ),
            tool(
                "google_drive",
                "Search, read, upload, or share Google Drive files and Google Docs. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["search", "list", "read", "upload", "share"], "description": "Action: 'search', 'list', 'read', 'upload' (from a public or Slack file URL, or text), or 'share' (anyone with the link)."},
                    "query": {"type": "string", "description": "Search term for file names or content."},
                    "file_id": {"type": "string", "description": "Drive file ID or URL to read or share."},
                    "limit": {"type": "integer", "description": "Max files to return (default 10)."},
                    "url": {"type": "string", "description": "Public or Slack file URL to download for action='upload'."},
                    "content": {"type": "string", "description": "Text to save as a new Drive file for action='upload'."},
                    "name": {"type": "string", "description": "File name for action='upload'."},
                    "mime_type": {"type": "string", "description": "MIME type for action='upload' (defaults to text/plain or the downloaded type)."},
                    "folder_id": {"type": "string", "description": "Optional Drive folder ID for action='upload'."},
                    "role": {"type": "string", "enum": ["reader", "commenter", "writer"], "description": "Permission level for action='share' (default reader)."},
                    "share": {"type": "boolean", "description": "For action='upload', also make the new file readable by anyone with the link."},
                },
                ["action"],
            ),
            tool(
                "google_docs",
                "Create a Google Doc, append text to one, or read one. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["create", "append", "read"], "description": "Action: 'create', 'append', or 'read'."},
                    "title": {"type": "string", "description": "Doc title for action='create'."},
                    "content": {"type": "string", "description": "Text to write for action='create' or 'append'."},
                    "document_id": {"type": "string", "description": "Doc ID or URL for action='append' or 'read'."},
                    "max_chars": {"type": "integer", "description": "Max characters to return for action='read' (default 6000)."},
                },
                ["action"],
            ),
            tool(
                "google_sheets",
                "Read a Google Sheets range, append rows, update cells, or create a spreadsheet. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["read", "append", "update", "create"], "description": "Action: 'read', 'append' (add rows), 'update' (overwrite a range), or 'create'."},
                    "spreadsheet_id": {"type": "string", "description": "Spreadsheet ID or URL for read/append/update."},
                    "range": {"type": "string", "description": "A1 range such as 'Sheet1!A1:D20' or 'A1' (defaults to the first sheet)."},
                    "values": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}, "description": "Rows of cell values for append/update, e.g. [[\"date\", \"item\", \"cost\"]]."},
                    "title": {"type": "string", "description": "Spreadsheet title for action='create'."},
                    "allow_formulas": {"type": "boolean", "description": "Write cells starting with = + - @ as formulas. Default false, which stores them as plain text."},
                },
                ["action"],
            ),
            tool(
                "google_tasks",
                "List, add, complete, or delete Google Tasks, or list task lists. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["list", "add", "complete", "delete", "lists"], "description": "Action: 'list', 'add', 'complete', 'delete', or 'lists'."},
                    "title": {"type": "string", "description": "Task title for action='add'."},
                    "notes": {"type": "string", "description": "Optional notes for action='add'."},
                    "due": {"type": "string", "description": "Optional due date for action='add', e.g. '2026-12-07' or an ISO datetime."},
                    "task_id": {"type": "string", "description": "Task ID for action='complete' or 'delete'."},
                    "tasklist_id": {"type": "string", "description": "Optional task list ID (see action='lists'); defaults to the primary list."},
                    "show_completed": {"type": "boolean", "description": "Include completed tasks in action='list'. Default false."},
                },
                ["action"],
            ),
            tool(
                "google_contacts",
                "Search your Google contacts for a name or email address. Owner/admin only.",
                {
                    "query": {"type": "string", "description": "Name, nickname, or email to search for."},
                    "limit": {"type": "integer", "description": "Max contacts to return (default 10)."},
                },
                ["query"],
            ),
            tool(
                "google_slides",
                "Read a Google Slides deck's text, or create a deck with title/body slides. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["read", "create"], "description": "Action: 'read' or 'create'."},
                    "presentation_id": {"type": "string", "description": "Presentation ID or URL for action='read'."},
                    "title": {"type": "string", "description": "Deck title for action='create'."},
                    "slides": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "Slide title."},
                                "body": {"type": "string", "description": "Slide body text."},
                            },
                            "required": ["title"],
                        },
                        "description": "Slides to add for action='create', in order.",
                    },
                },
                ["action"],
            ),
            tool(
                "google_api",
                "Google API-key extras: YouTube channel stats and latest video, Maps travel time or place search, Translate, and Books. Needs a Google API key from `/nugget setup apis`. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["youtube_channel", "travel_time", "places", "translate", "books"], "description": "Action: 'youtube_channel', 'travel_time', 'places', 'translate', or 'books'."},
                    "query": {"type": "string", "description": "Channel name, place, or book search; text for translate."},
                    "text": {"type": "string", "description": "Text to translate for action='translate'."},
                    "origin": {"type": "string", "description": "Starting address/place for action='travel_time'."},
                    "destination": {"type": "string", "description": "Destination address/place for action='travel_time'."},
                    "mode": {"type": "string", "enum": ["driving", "walking", "bicycling", "transit"], "description": "Travel mode for action='travel_time' (default driving)."},
                    "to": {"type": "string", "description": "Target language code for action='translate' (e.g. 'es')."},
                    "from": {"type": "string", "description": "Optional source language code for action='translate'."},
                },
                ["action"],
            ),
            tool(
                "google_search_console",
                "Google Search Console: list verified sites, or show top search queries or pages with clicks, impressions, CTR and position. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["sites", "queries", "pages"], "description": "Action: 'sites', 'queries' (search terms), or 'pages'."},
                    "site": {"type": "string", "description": "Site URL or sc-domain property; optional when only one site is verified."},
                    "days": {"type": "integer", "description": "Lookback window in days (default 28)."},
                    "limit": {"type": "integer", "description": "Max rows to return (default 20)."},
                },
                ["action"],
            ),
            tool(
                "google_analytics",
                "Google Analytics 4: top pages with sessions/users/views, or realtime active users. Needs the GA4 property id. Owner/admin only.",
                {
                    "action": {"type": "string", "enum": ["traffic", "realtime"], "description": "Action: 'traffic' (top pages) or 'realtime' (active users now)."},
                    "property_id": {"type": "string", "description": "GA4 property id, e.g. 123456789."},
                    "days": {"type": "integer", "description": "Lookback window in days for traffic (default 7)."},
                    "limit": {"type": "integer", "description": "Max rows to return (default 10)."},
                },
                ["action", "property_id"],
            ),
            tool(
                "mac_control",
                "Control or inspect your Mac: system status, frontmost app, battery, volume, open URLs/files, notifications, clipboard, running apps, lock, sleep, speak, or AppleScript. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["status", "volume", "frontmost", "open", "notify", "clipboard", "applescript", "apps", "run", "lock", "sleep", "say"],
                        "description": "Action: 'status' (Mac info, battery, volume), 'volume' (get/set output volume 0-100), 'frontmost' (active app), 'open' (open URL/file/app), 'notify' (system notification), 'clipboard' (read/set), 'applescript' (run AppleScript), 'apps' (list visible apps), 'run' (shell command), 'lock' (lock screen), 'sleep' (sleep the Mac), or 'say' (speak text).",
                    },
                    "level": {"type": "integer", "description": "Volume level 0-100 for action='volume'."},
                    "target": {"type": "string", "description": "URL, file path, or app name for action='open'."},
                    "text": {"type": "string", "description": "Text for notification, clipboard, or speech."},
                    "title": {"type": "string", "description": "Notification title (default 'Chicen Nugget')."},
                    "script": {"type": "string", "description": "AppleScript source code for action='applescript'."},
                    "command": {"type": "string", "description": "Terminal command for action='run'."},
                },
                ["action"],
            ),
            tool(
                "pending_access_requests",
                "List pending tier 2 access requests with ids and reasons. Owner/admin only.",
                {},
                [],
            ),
            tool(
                "get_stats",
                "Workspace stats: joins, leaves, access requests, polls, reminders. Owner/admin only.",
                {},
                [],
            ),
            tool(
                "fetch_url",
                "Read a public web page or API as plain text or JSON. Blocks private addresses. Owner/admin only. "
                "Long pages come back in ~6000-char windows with a footer giving the total; pass `offset` to read "
                "the next window, or `find` to jump straight to a phrase (the clause you need is often past the first window).",
                {
                    "url": {"type": "string", "description": "Public http(s) URL."},
                    "offset": {"type": "integer", "description": "Character offset to start reading from (default 0)."},
                    "find": {
                        "type": "string",
                        "description": "Case-insensitive phrase. Returns the passages around each match instead of the page start.",
                    },
                },
                ["url"],
            ),
            tool(
                "search_web",
                "Search the live web for current information, documentation, news, or answers. Owner/admin only.",
                {"query": {"type": "string", "description": "Search query."}},
                ["query"],
            ),
            tool(
                "generate_image",
                "Generate or edit an AI image from a prompt and post it to the channel or DM. Without reference_images it creates a new image. With reference_images it edits or combines existing images (owner/admin only), including adding something to a Slack profile picture (pfp): pass 'me', 'owner', '@name' or a user id for a pfp; 'attached' for an image on the triggering message or elsewhere in this thread; a Slack file id (like F0123ABCD) or Slack file URL; or a public http(s) image URL. Up to 4 images. Generating from scratch is open to the owner/admin and anyone on the image allowlist.",
                {
                    "prompt": {
                        "type": "string",
                        "description": "Visual prompt describing the image to generate, or how to edit the reference images.",
                    },
                    "ratio": {
                        "type": "string",
                        "description": "Aspect ratio: '1:1', '16:9', '9:16', '4:3', '3:4'. Default '1:1'.",
                    },
                    "reference_images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Existing images to edit or combine (up to 4, owner/admin only): 'me' / 'owner' / '@name' / a user id for a Slack profile picture (pfp), 'attached' for an image on this message or thread, a Slack file id or Slack file URL, or a public image URL. Omit to generate from scratch.",
                    },
                },
                ["prompt"],
            ),
            tool(
                "overlay_image",
                "Overlay one image on top of another locally with Pillow (no image generation model, no AI cost) and post the result to the channel or DM. Owner/admin only. Use for adding a transparent PNG/SVG sticker or an emoji onto a profile picture or screenshot. base accepts 'me'/'owner'/'@name'/a user id for a Slack profile picture (pfp), 'attached' for an image on this message or in the thread, a Slack file id or Slack file URL, or a public image URL. overlay accepts the same image references, an emoji shortcode like ':santa:' or a Unicode emoji, or an SVG/PNG/JPEG/WebP/GIF URL/file.",
                {
                    "base": {
                        "type": "string",
                        "description": "Base image: 'me' / 'owner' / '@name' / a user id for a Slack profile picture, 'attached' for an image on this message or thread, a Slack file id or URL, or a public image URL.",
                    },
                    "overlay": {
                        "type": "string",
                        "description": "Image to put on top: an emoji shortcode like ':santa:' (workspace or standard emoji), a Unicode emoji, 'attached', a Slack file id/URL, or a public PNG/JPEG/WebP/GIF/SVG image URL. SVG overlays need Chromium.",
                    },
                    "position": {
                        "type": "string",
                        "enum": [
                            "top",
                            "top-left",
                            "top-right",
                            "center",
                            "bottom",
                            "bottom-left",
                            "bottom-right",
                        ],
                        "description": "Where to place the overlay when x_percent/y_percent are omitted. Default 'top' (centered at the top, good for hats on pfps).",
                    },
                    "x_percent": {
                        "type": "number",
                        "description": "Optional overlay top-left x as a percent of the base width (0=left, 50=center; negative allowed).",
                    },
                    "y_percent": {
                        "type": "number",
                        "description": "Optional overlay top-left y as a percent of the base height (0=top, 50=middle; negative allowed).",
                    },
                    "width_percent": {
                        "type": "number",
                        "description": "Overlay width as a percent of the base width, 1-100. Default 45.",
                    },
                    "rotate_degrees": {
                        "type": "number",
                        "description": "Rotate the overlay in degrees; positive is clockwise and negative is counter-clockwise (e.g. 15 tilts right, -15 tilts left). Default 0.",
                    },
                    "opacity": {
                        "type": "number",
                        "description": "Overlay opacity from 0 to 1. Default 1.",
                    },
                    "flip_horizontal": {
                        "type": "boolean",
                        "description": "Mirror the overlay horizontally. Default false.",
                    },
                },
                ["base", "overlay"],
            ),
            tool(
                "speak",
                "Generate a voice clip with Qwen3 TTS and upload it to the current Slack conversation. Use when someone asks for a voice message, audio, or to say something out loud. Owner/admin only.",
                {
                    "text": {
                        "type": "string",
                        "description": "Exact words to speak. Keep it conversational and under the configured character cap.",
                    },
                    "voice": {
                        "type": "string",
                        "description": "Optional preset voice: Aiden or Ryan (English), Serena/Vivian/Dylan/Eric/Uncle_fu (Chinese), Ono_anna (Japanese), Sohee (Korean). Defaults to setup.",
                    },
                    "language": {
                        "type": "string",
                        "description": "Optional language: auto, English, Chinese, Japanese, Korean, French, German, Italian, Spanish, Portuguese or Russian.",
                    },
                    "style": {
                        "type": "string",
                        "description": "Optional style instruction, e.g. 'speak slowly and calmly' or 'excited tone'.",
                    },
                },
                ["text"],
            ),
            tool(
                "make_chart",
                "Render a chart from data as a PNG and upload it to the conversation. Owner/admin only.",
                {
                    "type": {
                        "type": "string",
                        "enum": ["bar", "line", "pie", "scatter", "hist"],
                        "description": "Chart type. Default 'bar'.",
                    },
                    "title": {"type": "string", "description": "Chart title."},
                    "x_label": {"type": "string", "description": "X axis label."},
                    "y_label": {"type": "string", "description": "Y axis label."},
                    "labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Category labels for the first series.",
                    },
                    "values": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Numbers for the first series, in the same order as labels.",
                    },
                    "series": {
                        "type": "array",
                        "description": "Optional extra series: [{'name': 'series name', 'values': [1, 2, 3]}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "values": {"type": "array", "items": {"type": "number"}},
                            },
                            "required": ["name", "values"],
                        },
                    },
                },
                [],
            ),
            tool(
                "make_deck",
                "Build a PowerPoint (.pptx) deck from a title and slides, then upload it to the conversation. Owner/admin only.",
                {
                    "title": {"type": "string", "description": "Deck title."},
                    "subtitle": {"type": "string", "description": "Optional subtitle for the title slide."},
                    "slides": {
                        "type": "array",
                        "description": "Slides in order: [{'title': '...', 'bullets': ['...'], 'notes': 'optional speaker notes'}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "bullets": {"type": "array", "items": {"type": "string"}},
                                "notes": {"type": "string"},
                            },
                            "required": ["title"],
                        },
                    },
                },
                ["title", "slides"],
            ),
            tool(
                "export_emoji",
                "Export a custom workspace emoji or a standard Unicode emoji as a downloadable PNG. In a channel the image goes to an ephemeral message only the requester can see, the png is also saved in their dms so Slack lets them download it, and their message gets a checkmark; in a DM it is just a normal file message. Pass `name` like `:peak:`, `:bald_man:`, or the emoji itself, or omit it to export the emoji from the message being replied to. After a successful export, output exactly [NO_REPLY] because the tool already delivered it.",
                {
                    "name": {
                        "type": "string",
                        "description": "Emoji shortcode or name, e.g. ':peak:', ':bald_man:', or the emoji itself. Omit to use an emoji in the triggering or quoted message.",
                    },
                    "background": {
                        "type": "string",
                        "description": "Optional PNG background: 'transparent' (default), 'white', 'black', a color name, or a hex color like '#101010'.",
                    },
                    "size": {
                        "type": "integer",
                        "description": "Square output size in pixels, 64-1024. Default 512.",
                    },
                },
                [],
            ),
            tool(
                "add_emoji",
                "Add a new custom emoji (still or animated) to the Slack workspace as Boi. Anyone may use it. The image comes from `image_url`, from an image attached to the triggering message or the thread's first message, or from `stack`: a list of 2-8 image references (emoji shortcodes like ':well:', Unicode emoji, image URLs, or Slack file ids) composed into one image - the usual way to make a 'three :well: stacked' emoji. The image is shrunk to 128px and under 128KB automatically, and gifs stay animated. Every upload is logged with who asked. Actions: `add` (default) needs `name`; `log` lists recent uploads with who added them (optionally filtered by `name` or `user`); `set_log_channel` (owner/admin, approval card) sets or clears the channel that gets a line per upload; `enable`/`disable` (owner/admin, approval card) turn uploads on or off. After a successful add, reply with one short line using the new emoji.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["add", "log", "set_log_channel", "enable", "disable"],
                        "description": "What to do. Default add.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Emoji name, e.g. 'party-nugget' or ':party-nugget:'. Lowercase letters, numbers, - _ and '. For log, filters to this name.",
                    },
                    "image_url": {
                        "type": "string",
                        "description": "Optional public image link (png, jpg, gif, webp). Omit to use an image attached to the message.",
                    },
                    "stack": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2-8 image references to tile into one emoji: shortcodes like ':well:', Unicode emoji, image URLs, Slack file ids or 'attached'.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["vertical", "horizontal"],
                        "description": "How to tile `stack` images. Default vertical (on top of each other).",
                    },
                    "user": {
                        "type": "string",
                        "description": "For log: a Slack user id to filter by.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "For set_log_channel: channel id, or 'none' to stop logging to a channel.",
                    },
                },
                [],
            ),
            tool(
                "flaron",
                "Query the public Hack Club Slack directory (flaron.halceon.dev). Actions: user, channel, user_search, channel_search, channel_by_name, channel_managers, channel_members, app, emoji, command, promote.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "user",
                            "channel",
                            "user_search",
                            "channel_search",
                            "channel_by_name",
                            "channel_managers",
                            "channel_members",
                            "app",
                            "emoji",
                            "command",
                            "promote",
                        ],
                        "description": "Which lookup to perform.",
                    },
                    "id": {"type": "string", "description": "Slack id for user/channel/app/etc."},
                    "name": {"type": "string", "description": "Name for channel_by_name, emoji, or command."},
                    "query": {"type": "string", "description": "Search term for user_search or channel_search."},
                },
                ["action"],
            ),
            tool(
                "fetch_slack_message",
                "Fetch the actual text and author of a specific Slack message. Pass a Slack permalink/URL or channel:timestamp reference. Owner/admin only.",
                {"ref": {"type": "string", "description": "Slack permalink URL or channel:timestamp."}},
                ["ref"],
            ),
            tool(
                "thread_permalink",
                "Get a shareable Slack permalink for a thread or message. Pass a permalink, channel:timestamp, or omit for the current thread. Owner/admin only.",
                {
                    "ref": {
                        "type": "string",
                        "description": "Slack permalink URL or channel:timestamp. Omit for the current thread.",
                    }
                },
                [],
            ),
            tool(
                "summarize_thread",
                "Read a whole Slack thread (paginates past 200 replies), summarize it, and answer a specific question from it when asked. Long threads are compressed slice by slice into one TLDR, with keyword and semantic scans over every reply for the question. Set deep=true for a slower, quote-first scan that rephrases the question and reads every slice without thinning. Pass a permalink to the thread or omit to use the current thread. Owner/admin only, plus members in channels listed in AI_THREAD_SUMMARY_CHANNELS.",
                {
                    "ref": {
                        "type": "string",
                        "description": "Slack permalink URL, or omit for the current thread.",
                    },
                    "question": {
                        "type": "string",
                        "description": "A specific question to answer from the thread, e.g. 'who has the domain renewal code'. Also returns the tldr.",
                    },
                    "deep": {
                        "type": "boolean",
                        "description": "Slower, more thorough question mode: expands the question into search phrasings, scans every slice without thinning, and returns verified quotes. Use for indirect questions, or when a normal pass says it couldn't find the answer.",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional angle for the tldr, e.g. 'just decisions' or 'what did they say about pricing'. Use question for a direct question instead.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max replies to read. Default THREAD_SUMMARY_MAX_MESSAGES (2000).",
                    },
                },
                [],
            ),
            tool(
                "ocr_document",
                "Extract text and markdown from an image or PDF document URL using Hack Club AI Mistral OCR. Owner/admin only.",
                {"url": {"type": "string", "description": "Public URL of an image (PNG, JPG, WebP) or PDF."}},
                ["url"],
            ),
            tool(
                "public_holidays",
                "Look up upcoming public holidays for a country via Nager.Date. Default country is US.",
                {
                    "country": {"type": "string", "description": "2-letter country code, e.g. US, NL, CA, GB. Default US."},
                    "year": {"type": "integer", "description": "Optional 4-digit calendar year."},
                },
                [],
            ),
            tool(
                "check_emails",
                "Check recent or unread emails via IMAP, search your inbox, or read a specific email. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["unread", "recent", "search", "read"],
                        "description": "What to do: 'unread' (default), 'recent', 'search', or 'read'.",
                    },
                    "query": {"type": "string", "description": "Search keyword or sender for action='search'."},
                    "email_id": {"type": "string", "description": "Email ID/number to read full content for action='read'."},
                    "folder": {"type": "string", "description": "Mailbox folder, default 'INBOX'."},
                    "limit": {"type": "integer", "description": "How many emails to return, 1-20. Default 5."},
                },
                [],
            ),
            tool(
                "hackatime_stats",
                "Look up Hack Club Hackatime coding time, streak, and top languages for a user.",
                {
                    "username": {
                        "type": "string",
                        "description": "Hackatime/GitHub username. Defaults to GITHUB_USERNAME when set.",
                    },
                },
                [],
            ),
            tool(
                "github_info",
                "Look up GitHub repositories, issues, pull requests, commits, releases, workflow runs, notifications, or user profiles.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["user", "repo", "commits", "release", "issues", "prs", "issue", "runs", "notifications"],
                        "description": "Action: 'repo' (default), 'issues', 'prs', 'issue', 'commits', 'release', 'runs' (GitHub Actions), 'notifications', or 'user'.",
                    },
                    "target": {
                        "type": "string",
                        "description": "Username (for 'user'), 'owner/repo' (for 'repo', 'commits', 'release', 'issues', 'prs'), or 'owner/repo#123' (for 'issue'). Defaults to REPO_URL when set.",
                    },
                    "state": {
                        "type": "string",
                        "enum": ["open", "closed", "all"],
                        "description": "Filter state for 'issues' or 'prs': 'open' (default), 'closed', or 'all'.",
                    },
                    "number": {
                        "type": "integer",
                        "description": "Specific issue or pull request number (for action='issue').",
                    },
                },
                ["action"],
            ),
            tool(
                "github_write",
                "Create PRs and issues, comment, review, close, reopen or merge pull requests, or commit and push a sandbox branch and open a PR. Owner/admin only, DM only. close, merge and push_branch require confirm=true and an explicit owner request.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "create_pr",
                            "comment",
                            "review",
                            "close",
                            "reopen",
                            "merge",
                            "create_issue",
                            "push_branch",
                        ],
                        "description": "Write action.",
                    },
                    "sandbox": {
                        "type": "string",
                        "description": "For push_branch: sandbox name containing the repo.",
                    },
                    "branch": {
                        "type": "string",
                        "description": "For push_branch: new branch name, e.g. 'boi/fix-login'.",
                    },
                    "message": {
                        "type": "string",
                        "description": "For push_branch: commit message.",
                    },
                    "open_pr": {
                        "type": "boolean",
                        "description": "For push_branch: open a PR after pushing. Default false.",
                    },
                    "preview": {
                        "type": "boolean",
                        "description": "For push_branch: return status and diff stat without committing or pushing.",
                    },
                    "repo": {
                        "type": "string",
                        "description": "owner/repo. Defaults to REPO_URL when set.",
                    },
                    "number": {
                        "type": "integer",
                        "description": "PR or issue number for comment/review/close/reopen/merge.",
                    },
                    "title": {
                        "type": "string",
                        "description": "PR or issue title for create actions.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Comment, review, PR or issue body.",
                    },
                    "head": {
                        "type": "string",
                        "description": "For create_pr: source branch.",
                    },
                    "base": {
                        "type": "string",
                        "description": "For create_pr: target branch. Default main.",
                    },
                    "draft": {
                        "type": "boolean",
                        "description": "For create_pr: open as a draft.",
                    },
                    "event": {
                        "type": "string",
                        "enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"],
                        "description": "For review: default COMMENT.",
                    },
                    "method": {
                        "type": "string",
                        "enum": ["merge", "squash", "rebase"],
                        "description": "For merge: default squash.",
                    },
                    "labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "For create_issue: labels.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Required for close and merge.",
                    },
                },
                ["action"],
            ),
            tool(
                "run_code",
                "Execute a short Python snippet and return stdout/stderr. Runs as the bot's OS user with no filesystem or network isolation, so treat it as shell access. Owner/admin only, DMs only.",
                {"code": {"type": "string", "description": "Python 3 code to execute."}},
                ["code"],
            ),
            tool(
                "hacker_news",
                "Fetch top stories, discussions, and links from Hacker News (top, new, best, ask, show). Owner/admin only.",
                {
                    "category": {
                        "type": "string",
                        "enum": ["top", "new", "best", "ask", "show"],
                        "description": "Category: 'top' (default), 'new', 'best', 'ask', or 'show'.",
                    },
                    "limit": {"type": "integer", "description": "Number of stories, 1-10. Default 5."},
                },
                [],
            ),
            tool(
                "http_status",
                "Inspect a website, host or API: check response status, latency, headers, and redirect chains. Owner/admin only.",
                {"url": {"type": "string", "description": "URL or domain name to test."}},
                ["url"],
            ),
            tool(
                "dog_fact",
                "Get a random real dog fact for the doggy taco fellas.",
                {},
                [],
            ),
            tool(
                "taco_recipe",
                "Generate a creative taco recipe or delicious taco inspiration for the doggy taco fellas.",
                {"theme": {"type": "string", "description": "Optional theme: 'spicy', 'breakfast', 'crispy', 'street', 'birria', 'vegan'."}},
                [],
            ),
            tool(
                "urban_dict",
                "Look up modern slang, terms, or internet memes on Urban Dictionary with definitions and examples.",
                {"term": {"type": "string", "description": "The word or phrase to look up."}},
                ["term"],
            ),
            tool(
                "bot_config",
                "View or change bot runtime settings. Covers recaps/welcome/ambient settings and AI settings (ai_model, ai_provider, ai_fallback_model, ai_assistant_model, ai_code_model, ai_router_models, ai_jev_fallback_models, ai_router_provider, ai_router_supports_tools, ai_router_model_tools). Owner/admin only. ai_jev_fallback_models is the ordered Jev decision-model list tried on the fallback router when Hack Club AI's Jev fails (value 'skip' turns it off, 'off' resets to the default oc/jev-1.13-free then openrouter/typesafe/jev-1.13). For fallback tools, set key='ai_router_model_tools': value='deepseek 4.1 flash free' (no '=') turns tools on only for the matching configured fallback models and off for every other; value='provider/model=off' disables one explicitly; value='off' clears. ai_router_supports_tools is only the default for models without a per-model rule. Use ambient_ai=off for ping-only mode (mentions, name calls, DMs and threads the bot is already in still work). ambient_channels is the unprompted-reply whitelist: channel ids or #names, '*' for everywhere, or 'none'. Setting a non-empty whitelist turns ambient replies on.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["get", "set", "list", "reset"],
                        "description": "Action: 'get', 'set', 'list', or 'reset'.",
                    },
                    "key": {
                        "type": "string",
                        "description": "Setting name, e.g. 'recaps', 'welcome_message', 'ambient_ai', 'ambient_channels', 'ai_model', 'ai_router_models', 'ai_router_supports_tools', or 'ai_router_model_tools'.",
                    },
                    "value": {
                        "type": "string",
                        "description": "New value to set (e.g. 'off', 'on', 'false', 'true', 'dm', a channel ID, or for ai_router_model_tools: 'deepseek 4.1 flash free' / 'provider/model=off').",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Optional channel ID or #name for per-channel settings like 'recaps'.",
                    },
                },
                ["action"],
            ),
            tool(
                "nugget_command",
                "Run any /nugget subcommand on the owner's behalf from natural chat, so nobody has to type the slash command. Covers secret and normal chats, reminders, polls, config, stats, setup and the rest. A setup area (like `setup welcome`) starts a guided chat instead of a modal: this returns the questions to ask, one at a time. Owner/admin only.",
                {
                    "command": {
                        "type": "string",
                        "description": "Command text after `/nugget`, e.g. 'secret about rust', 'chat new project', 'setup welcome', 'config welcomer off', 'remind 10m standup', 'chats'.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Required for destructive commands (forget, burn, close a poll, disconnect an integration). Only true after the owner explicitly said yes.",
                    },
                },
                ["command"],
            ),
            tool(
                "image_access",
                "List, add or remove people allowed to use image generation. Admins always have access. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "remove"],
                        "description": "Action: 'list', 'add', or 'remove'.",
                    },
                    "user": {
                        "type": "string",
                        "description": "Slack user id or @mention for add/remove.",
                    },
                },
                ["action"],
            ),
            tool(
                "system_diagnostics",
                "Inspect server and host diagnostics: host OS, uptime, CPU load, memory usage, disk space, Python runtime, and SQLite database size. Owner/admin only.",
                {},
                [],
            ),
            tool(
                "manage_tasks",
                "Manage a persistent personal to-do checklist in SQLite: add, list, complete, uncomplete, delete, or clear tasks.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["add", "list", "complete", "uncomplete", "delete", "clear_completed"],
                        "description": "Action: 'add', 'list', 'complete', 'uncomplete', 'delete', or 'clear_completed'.",
                    },
                    "title": {"type": "string", "description": "Task description for action='add'."},
                    "task_id": {"type": "integer", "description": "Task ID number for complete, uncomplete, or delete."},
                    "show_all": {"type": "boolean", "description": "Whether to list completed tasks as well as pending. Default false."},
                },
                ["action"],
            ),
            tool(
                "inspect_code",
                "Inspect local codebase files in the bot repository: read file contents, list directories, or search code. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["read", "list", "search"],
                        "description": "Action: 'read' (default), 'list', or 'search'.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Relative file or directory path in the repo (e.g. 'bot/ai/tools.py', 'prompts', or empty for root).",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Search pattern (text or regex) for action='search'.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Line number to start reading from (1-based, default 1) for action='read'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines to read for action='read' (default 150).",
                    },
                },
                ["action"],
            ),
            tool(
                "clone_repo",
                "Shallow clone a remote Git repository into an isolated sandbox, inspect its files (list, read, or search), and auto-delete immediately after. For anything you need across turns or want to run commands in, use `sandbox` instead. Owner/admin only.",
                {
                    "repo_url": {
                        "type": "string",
                        "description": "Git URL (https://...) or GitHub 'owner/repo' shorthand.",
                    },
                    "action": {
                        "type": "string",
                        "enum": ["list", "read", "search"],
                        "description": "Action: 'list' (default), 'read', or 'search'.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Relative file or directory path within the cloned repository.",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Search pattern (text or regex) for action='search'.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Line number to start reading from (1-based, default 1) for action='read'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines to read for action='read' (default 150).",
                    },
                },
                ["repo_url"],
            ),
            tool(
                "sandbox",
                "Persistent workspace for repo investigation and shell work. Use this instead of `clone_repo` when a task spans turns or needs commands. Create a named sandbox (optionally cloning a repo), run commands, read/write/edit/search files, upload a file to Slack, and delete it when done. It stays on disk until deleted. Owner/admin only, DM only.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "create",
                            "list",
                            "info",
                            "exec",
                            "read",
                            "write",
                            "edit",
                            "diff",
                            "upload",
                            "jobs",
                            "job",
                            "list_files",
                            "search",
                            "delete",
                        ],
                        "description": "Action: 'create', 'list', 'info', 'exec', 'read', 'write', 'edit', 'diff', 'upload', 'jobs', 'job', 'list_files', 'search', or 'delete'.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Sandbox name (letters, numbers, dot, dash, underscore). Required for create and delete. For exec/read/list_files/search/info it defaults to the most recently updated sandbox.",
                    },
                    "repo_url": {
                        "type": "string",
                        "description": "For action='create': Git URL (https://...) or GitHub 'owner/repo' shorthand to clone in. Omit for an empty workspace.",
                    },
                    "command": {
                        "type": "string",
                        "description": "For action='exec': shell command to run inside the workspace, e.g. 'rg TODO', 'npm test', 'python script.py', or 'curl -L <url> -o page.html'.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "For action='exec' or 'diff': optional relative directory inside the sandbox to run in.",
                    },
                    "content": {
                        "type": "string",
                        "description": "For action='write': text to write. Max 2 MB.",
                    },
                    "find": {
                        "type": "string",
                        "description": "For action='edit': exact text to replace.",
                    },
                    "replace": {
                        "type": "string",
                        "description": "For action='edit': replacement text. Empty removes the match.",
                    },
                    "append": {
                        "type": "boolean",
                        "description": "For action='write': append instead of overwrite. Default false.",
                    },
                    "count": {
                        "type": "integer",
                        "description": "For action='edit': max replacements. 0 means all.",
                    },
                    "filename": {
                        "type": "string",
                        "description": "For action='upload': optional filename shown in Slack.",
                    },
                    "path": {
                        "type": "string",
                        "description": "For read/list_files/search: relative file or directory path inside the sandbox.",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "For action='search': text or regex to search for.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "For action='read': line number to start from (1-based, default 1).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "For action='read': maximum lines (default 150, max 500).",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "For action='exec': seconds before the command is killed. Default 120, max 600.",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "For action='exec': run it in the background and return a job id. Default false.",
                    },
                    "job_id": {
                        "type": "string",
                        "description": "For action='job': job id returned by a background exec.",
                    },
                },
                ["action"],
            ),
            tool(
                "api_request",
                "Call a connected third-party API with the stored token: Vercel, Cloudflare, Notion, Linear, Sentry, Resend, OpenAI, or Anthropic. Use the service's real docs for the path and body. Owner/admin only, DM only.",
                {
                    "service": {
                        "type": "string",
                        "enum": list(API_SERVICES),
                        "description": "Which connected service to call.",
                    },
                    "method": {
                        "type": "string",
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                        "description": "HTTP method. Default GET.",
                    },
                    "path": {
                        "type": "string",
                        "description": "API path after the service base URL, starting with '/', e.g. '/v6/deployments'.",
                    },
                    "query": {
                        "type": "object",
                        "description": "Optional query string parameters as key/value pairs.",
                    },
                    "body": {
                        "type": "object",
                        "description": "Optional JSON body for POST/PUT/PATCH/DELETE.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Required for POST/PUT/PATCH/DELETE. Without it you get a preview; tell the user what will change, get their yes, then repeat with confirm=true.",
                    },
                },
                ["service", "path"],
            ),
            tool(
                "browser",
                "Control a real headless Chromium browser: open public pages, read rendered text, click, fill forms, press keys, wait for elements, and take screenshots. Owner/admin only, DM only. Logged-in sites are not supported yet.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "open",
                            "read",
                            "screenshot",
                            "click",
                            "fill",
                            "press",
                            "wait",
                            "back",
                            "forward",
                            "reload",
                            "close",
                        ],
                        "description": "Browser action.",
                    },
                    "url": {
                        "type": "string",
                        "description": "For action='open': public http(s) URL.",
                    },
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for click/fill/wait.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text for action='fill'.",
                    },
                    "key": {
                        "type": "string",
                        "description": "Key for action='press', e.g. 'Enter' or 'Tab'.",
                    },
                    "full_page": {
                        "type": "boolean",
                        "description": "For action='screenshot': capture the full page. Default false.",
                    },
                },
                ["action"],
            ),
            tool(
                "daily_briefing",
                "Build a compact personal briefing for the owner: today's calendar, unread email, open tasks, reminders, weather, and GitHub notifications, using whatever is connected. Owner/admin only.",
                {
                    "days": {
                        "type": "integer",
                        "description": "Calendar window in days, 1-7. Default 1 (today and upcoming).",
                    },
                    "include": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional sections: calendar, email, tasks, reminders, weather, github. Default all connected sections.",
                    },
                },
                [],
            ),
            tool(
                "integration_setup",
                "Open the interactive integration setup panel in the owner's DM, show connection status, or disconnect one integration. Use this instead of asking the owner to edit .env. Owner/admin only.",
                {
                    "action": {
                        "type": "string",
                        "enum": ["panel", "status", "disconnect"],
                        "description": "Action: 'panel' (DM setup buttons), 'status', or 'disconnect'.",
                    },
                    "integration": {
                        "type": "string",
                        "enum": [
                            "google",
                            "mac",
                            "github",
                            "email",
                            "apis",
                            "slack",
                            "ai",
                            "voice",
                            "images",
                            "welcome",
                            "fallback",
                            "watchers",
                            "storage",
                            "channels",
                        ],
                        "description": "Which integration for action='panel' or 'disconnect'. Omit for all.",
                    },
                },
                ["action"],
            ),
        ]
        return self._filter_tools(tools)

    def _filter_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Only expose tools whose backing service is actually configured."""
        if self.db is None:
            return tools
        hidden: set[str] = set()
        settings = self.settings
        if not getattr(settings, "browser_enabled", True):
            hidden.add("browser")
        if not images.imagine_config(settings, self.db).model:
            hidden.add("generate_image")
        if not tts.voice_config(settings, self.db).model:
            hidden.add("speak")
        if not isinstance(getattr(settings, "ai_embedding_model", None), str) or not settings.ai_embedding_model:
            hidden.add("search_memory")
        if not (
            getattr(settings, "slack_user_token", None)
            or getattr(settings, "slack_web_token", None)
        ):
            hidden.update({"slack_status", "slack_dnd", "slack_activity"})
        if not integrations.github_config(self.db, settings).get("token"):
            hidden.add("github_write")
        google = integrations.google_credentials(self.db, settings)
        if not (google.get("refresh_token") or google.get("access_token")):
            hidden.update(
                {
                    "google_calendar",
                    "gmail",
                    "google_drive",
                    "google_docs",
                    "google_sheets",
                    "google_tasks",
                    "google_contacts",
                    "google_slides",
                    "google_search_console",
                    "google_analytics",
                }
            )
        imap = integrations.imap_config(self.db, settings)
        if not (imap.get("host") and imap.get("user") and imap.get("password")):
            hidden.add("check_emails")
        mac = integrations.mac_config(self.db, settings)
        if not mac.get("url") and sys.platform != "darwin":
            hidden.add("mac_control")
        if not any(api_key_status(self.db, settings).values()):
            hidden.add("api_request")
        if not integrations.google_api_key(self.db, settings):
            hidden.add("google_api")
        return [
            tool
            for tool in tools
            if tool.get("function", {}).get("name") not in hidden
        ]

    # ---------------------------------------------------------------- dispatch
    async def execute(self, name: str, args: Any, ctx: ToolContext) -> str:
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except Exception:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if getattr(ctx, "ephemeral", False) and name not in self.secret_tool_names():
            return _error("that tool isn't available in a secret chat")
        # A non-owner caller may only run the small guest set, whatever the model
        # was told. The schema already hides the rest, but prompt injection can
        # name a tool directly and not every handler is a permission check.
        if not (ctx.is_owner or ctx.is_admin) and not getattr(ctx, "approval_token", ""):
            guest_allowed = self.GUEST_TOOLS | self.GUEST_EXTRA_TOOLS
            if name not in guest_allowed:
                return _error("only the owner/admin can use that tool")
        if not getattr(ctx, "approval_token", ""):
            try:
                from bot.features.approvals import maybe_require_approval

                pending = await maybe_require_approval(name, args, ctx)
            except Exception:  # noqa: BLE001 - fail closed
                logger.exception("approval check failed for %s", name)
                return _error("the approval check failed, so the action was not run")
            if pending is not None:
                return pending
        try:
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                return _error(f"unknown tool: {name}")
            return await handler(args, ctx)
        except Exception as exc:
            logger.exception("tool %s failed", name)
            return _error(f"tool failed: {redact_error(str(exc), 160)}")

    # ------------------------------------------------------------------ tools
    def _canvas_token(self, ctx: ToolContext) -> str:
        token = str(getattr(ctx.settings, "slack_bot_token", "") or "")
        if not token:
            token = str(getattr(ctx.bot_client, "token", "") or "")
        return token

    async def _tool_mcp_list(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can use MCP servers")
        wanted = str(args.get("server") or "").strip().lower()
        rows = ctx.db.mcp_servers()
        if wanted:
            rows = [row for row in rows if row["name"] == wanted]
        payload = []
        for row in rows:
            try:
                tools = json.loads(row.get("tools_json") or "[]")
            except (TypeError, ValueError):
                tools = []
            payload.append(
                {
                    "name": row["name"],
                    "url": row["url"],
                    "enabled": bool(row.get("enabled")),
                    "last_error": row.get("last_error") or "",
                    "tools": [
                        {
                            "name": tool.get("name"),
                            "description": str(tool.get("description") or "")[:300],
                            "read_only": bool(
                                (tool.get("annotations") or {}).get("readOnlyHint")
                            ),
                        }
                        for tool in tools
                        if isinstance(tool, dict)
                    ],
                }
            )
        return _json(payload)

    async def _tool_mcp_call(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can use MCP servers")
        from bot.ai import mcp
        from bot.features.mcp import refresh_server, server_token

        name = str(args.get("server") or "").strip().lower()
        tool_name = str(args.get("tool") or "").strip()
        if not name or not tool_name:
            return _error("server and tool are required")
        server = ctx.db.mcp_server(name)
        if server is None:
            return _error(f"no MCP server named {name!r}")
        if not server.get("enabled"):
            return _error(f"MCP server {name!r} is disabled")
        try:
            tool_list = json.loads(server.get("tools_json") or "[]")
        except (TypeError, ValueError):
            tool_list = []
        known = [
            tool for tool in tool_list if isinstance(tool, dict) and tool.get("name") == tool_name
        ]
        if not known:
            ok, message = await refresh_server(ctx.db, server)
            if not ok:
                return _error(f"could not load tools from {name!r}: {message}")
            server = ctx.db.mcp_server(name) or server
            try:
                tool_list = json.loads(server.get("tools_json") or "[]")
            except (TypeError, ValueError):
                tool_list = []
            known = [
                tool for tool in tool_list
                if isinstance(tool, dict) and tool.get("name") == tool_name
            ]
            if not known:
                return _error(f"{name!r} has no tool named {tool_name!r}")
        arguments = args.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            return await mcp.call_tool(
                str(server["url"]),
                server_token(ctx.db, server),
                tool_name,
                arguments,
                read_only=mcp.tool_is_read_only(known[0]),
            )
        except mcp.MCPError as exc:
            return _error(str(exc))

    async def _tool_skill_search(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can read playbooks")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        try:
            limit = _int_arg(args, "limit", 3, 1, 10)
        except (TypeError, ValueError):
            limit = 3
        from bot.ai.skills import search_skills

        matches = search_skills(query, limit=limit)
        if not matches:
            return _json(
                {
                    "skills": [],
                    "hint": "no playbook matched. try github, sandbox, deploy or media, or continue without one.",
                }
            )
        return _json(
            [
                {"name": skill.name, "description": skill.description}
                for skill in matches
            ]
        )

    async def _tool_skill_read(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can read playbooks")
        name = str(args.get("name") or "").strip()
        from bot.ai.skills import read_skill

        skill = read_skill(name)
        if skill is None:
            return _error(f"no playbook named {name!r}")
        return skill.body[:MAX_TOOL_RESULT]

    async def _tool_list_snippets(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can read snippets")
        query = str(args.get("query") or "").strip()
        rows = (
            ctx.db.search_snippets(query, limit=50)
            if query
            else ctx.db.list_snippets(50)
        )
        return _json(
            [
                {
                    "name": row["name"],
                    "uses": row["uses"],
                    "preview": row["body"][:200],
                }
                for row in rows
            ]
        )

    async def _tool_get_snippet(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can use snippets")
        name = re.sub(r"[^a-z0-9_-]+", "", str(args.get("name") or "").lower().lstrip("?"))
        if not name:
            return _error("name is required")
        row = ctx.db.use_snippet(name)
        if row is None:
            return _error(f"no snippet named ?{name}")
        body = str(row["body"])
        body = body.replace("{user}", f"<@{ctx.user_id}>").replace(
            "{channel}", f"<#{ctx.channel_id or ''}>"
        )
        return body[:MAX_TOOL_RESULT]

    async def _tool_faq_lookup(self, args: dict[str, Any], ctx: ToolContext) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        try:
            limit = _int_arg(args, "limit", 5, 1, 10)
        except (TypeError, ValueError):
            limit = 5
        entries = ctx.db.search_faq(query, limit=limit)
        if not entries:
            return _json(
                {
                    "entries": [],
                    "hint": "no FAQ entry matched. a human should answer, or add one with /nugget faq add.",
                }
            )
        return _json(
            {
                "entries": [
                    {
                        "id": row["id"],
                        "question": row["question"],
                        "answer": row["answer"],
                    }
                    for row in entries
                ]
            }
        )

    async def _tool_canvas_read(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can read canvases")
        canvas_id = str(args.get("canvas_id") or "").strip()
        if not canvas_id:
            return _error("canvas_id is required")
        try:
            data = await slack_canvas.read_canvas(
                ctx.client, canvas_id, token=self._canvas_token(ctx)
            )
        except slack_canvas.CanvasError as exc:
            return _error(str(exc))
        return _json(
            {
                "canvas_id": data["id"],
                "title": data.get("title", ""),
                "text": data.get("text", "")[:MAX_TOOL_RESULT],
            }
        )

    async def _tool_canvas_list(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can list canvases")
        raw = str(args.get("channel") or "").strip()
        channel_id = (await self._resolve_channel(ctx, raw)) if raw else None
        try:
            limit = _int_arg(args, "limit", 30, 1, 100)
        except (TypeError, ValueError):
            limit = 30
        try:
            files = await slack_canvas.list_canvases(
                ctx.client, channel_id=channel_id, limit=limit
            )
        except slack_canvas.CanvasError as exc:
            return _error(str(exc))
        return _json(files)

    async def _tool_canvas_create(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can create canvases")
        mode = str(args.get("mode") or "standalone").strip().lower()
        if mode not in {"standalone", "channel"}:
            return _error("mode must be standalone or channel")
        raw = str(args.get("channel") or "").strip()
        channel_id = (await self._resolve_channel(ctx, raw)) if raw else ctx.channel_id
        try:
            data = await slack_canvas.create_canvas(
                ctx.client,
                title=str(args.get("title") or "").strip() or None,
                markdown=str(args.get("markdown") or "").strip() or None,
                mode=mode,
                channel_id=channel_id,
            )
        except slack_canvas.CanvasError as exc:
            return _error(str(exc))
        return _json(data)

    async def _tool_canvas_edit(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can edit canvases")
        canvas_id = str(args.get("canvas_id") or "").strip()
        changes = args.get("changes")
        if not canvas_id or not isinstance(changes, list) or not changes:
            return _error("canvas_id and a non-empty changes list are required")
        try:
            await slack_canvas.edit_canvas(ctx.client, canvas_id, changes)
        except slack_canvas.CanvasError as exc:
            return _error(str(exc))
        return _json({"edited": canvas_id, "changes": len(changes)})

    async def _tool_canvas_sections(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can inspect canvases")
        canvas_id = str(args.get("canvas_id") or "").strip()
        if not canvas_id:
            return _error("canvas_id is required")
        types = args.get("section_types")
        contains = str(args.get("contains_text") or "").strip()
        criteria: dict[str, Any] = {}
        if isinstance(types, list) and types:
            criteria["section_types"] = [str(item) for item in types]
        if contains:
            criteria["contains_text"] = contains
        if not criteria:
            return _error("section_types or contains_text is required")
        try:
            sections = await slack_canvas.lookup_sections(ctx.client, canvas_id, criteria)
        except slack_canvas.CanvasError as exc:
            return _error(str(exc))
        return _json({"canvas_id": canvas_id, "sections": sections})

    async def _tool_delegate(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can delegate work")
        if ctx.delegate_depth >= 1:
            return _error("a subagent cannot delegate again")
        kind = str(args.get("kind") or "").strip().lower()
        if kind not in {"research", "explore"}:
            return _error("kind must be research or explore")
        task = str(args.get("task") or "").strip()
        if not task:
            return _error("task is required")
        agent = getattr(runtime, "agent", None)
        if agent is None:
            return _error("the agent is not running")
        from bot.ai.subagent import run_subagent

        try:
            return await run_subagent(agent, self, kind=kind, task=task, ctx=ctx)
        except Exception as exc:  # noqa: BLE001 - a helper failure is not the turn
            logger.exception("delegate failed")
            return _error(f"delegated helper failed: {redact_error(str(exc), 160)}")

    async def _tool_submit_feedback(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can file feedback about the bot")
        kind = str(args.get("kind") or "").strip().lower()
        if kind not in {"bug", "praise", "suggestion", "other"}:
            return _error("kind must be bug, praise, suggestion or other")
        body = str(args.get("body") or "").strip()
        if not body:
            return _error("body is required")
        message_ts = ctx.message_ts or f"tool:{int(time.time() * 1000)}:{ctx.user_id}"
        try:
            feedback_id = ctx.db.add_feedback(
                message_ts=message_ts,
                channel_id=ctx.channel_id or "",
                thread_ts=ctx.thread_ts,
                user_id=ctx.user_id,
                kind=kind,
                body=body[:4000],
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"could not save feedback: {redact_error(str(exc), 160)}")
        return _json({"logged": kind, "id": feedback_id})

    async def _tool_find_tools(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """Search the deferred half of the toolbox and load matches for this turn."""
        if not _need_owner(ctx):
            return _error("only the owner/admin can load extra tools")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        try:
            limit = _int_arg(args, "limit", 3, 1, 5)
        except (TypeError, ValueError):
            limit = 3

        deferred = [
            item
            for item in self.definitions
            if self._tool_name(item) in self.DEFERRED_TOOLS
        ]
        ranked = sorted(
            (
                (
                    _tool_score(
                        query,
                        self._tool_name(item),
                        str((item.get("function") or {}).get("description") or ""),
                    ),
                    item,
                )
                for item in deferred
            ),
            key=lambda pair: pair[0],
            reverse=True,
        )
        matches = [item for score, item in ranked if score >= 5][:limit]
        if not matches:
            return _json(
                {
                    "loaded": [],
                    "tools": [],
                    "hint": "nothing deferred matched that wording. try a different word, or pick from the names below.",
                    "deferred": sorted(self.DEFERRED_TOOLS),
                }
            )

        names = [self._tool_name(item) for item in matches]
        ctx.loaded_tools.update(names)
        return _json(
            {
                "loaded": names,
                "tools": [
                    {
                        "name": self._tool_name(item),
                        "description": (item.get("function") or {}).get("description", ""),
                        "parameters": (item.get("function") or {}).get("parameters", {}),
                    }
                    for item in matches
                ],
                "note": "these tools are now callable in this turn. call them directly.",
            }
        )

    async def _tool_schedule_task(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can schedule AI tasks")
        channel = ctx.channel_id or ""
        raw_channel = str(args.get("channel") or "").strip()
        if raw_channel:
            resolved = await self._resolve_channel(ctx, raw_channel)
            if not resolved:
                return _error(f"could not resolve channel {raw_channel!r}")
            channel = resolved
        if not channel:
            return _error("no channel to schedule in")
        task, error = ai_tasks.create_task(
            user_id=ctx.user_id,
            channel_id=channel,
            thread_ts=ctx.thread_ts,
            when_text=str(args.get("when") or ""),
            prompt=str(args.get("prompt") or ""),
        )
        if error:
            return _error(error)
        return _json(
            {
                "id": task["id"],
                "next_run": task["next_run"],
                "recurrence": task.get("recurrence"),
                "channel_id": channel,
            }
        )

    async def _tool_freedom(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("manage focus sessions")
        if not freedom.configured():
            return _error("freedom isn't configured (FREEDOM_API_BASE / FREEDOM_API_KEY).")
        action = str(args.get("action") or "").strip().lower()
        if action == "list_devices":
            mine, error = await freedom.mine_devices()
            if error:
                return _error(error)
            return _json(
                [
                    {"id": device_id, "name": device.get("name")}
                    for device_id, device in (mine or {}).items()
                ]
            )
        if action in {"list_sessions", "list_schedules"}:
            mine, error = await freedom.mine_devices()
            if error:
                return _error(error)
            ids = set((mine or {}).keys())
            data = await (freedom.sessions() if action == "list_sessions" else freedom.schedules())
            if data is None:
                return _error("freedom request failed.")
            keys = ("active", "upcoming") if action == "list_sessions" else ("schedules",)
            return _json(freedom.my_items(data, keys, ids))
        if action == "start_session":
            mine, error = await freedom.mine_devices()
            if error:
                return _error(error)
            device_ids = freedom.resolve_device_ids(args.get("devices") or [], mine or {})
            if isinstance(device_ids, str):
                return _error(device_ids)
            try:
                duration = _int_arg(args, "duration_minutes", 30, 1, 480)
            except (TypeError, ValueError):
                duration = 30
            data = await freedom.start_session(duration, device_ids)
            if data is None:
                return _error("freedom request failed.")
            return _json(data)
        if action in {"end_session", "delete_schedule"}:
            try:
                item_id = _int_arg(args, "id", 0, 0, 2**31 - 1)
            except (TypeError, ValueError):
                return _error("id is required")
            mine, error = await freedom.mine_devices()
            if error:
                return _error(error)
            ids = set((mine or {}).keys())
            data = await (freedom.sessions() if action == "end_session" else freedom.schedules())
            keys = ("active", "upcoming") if action == "end_session" else ("schedules",)
            allowed_items = freedom.my_items(data, keys, ids)
            if not any(int(item.get("id") or 0) == item_id for item in allowed_items):
                return _error("that id is not on the owner's allowlisted devices.")
            result = await (
                freedom.end_session(item_id) if action == "end_session" else freedom.delete_schedule(item_id)
            )
            return _json(result if result is not None else {"error": "request failed"})
        return _error("unknown freedom action")

    async def _tool_play_game(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("play a game")
        if not ctx.is_dm:
            return _error("games are DM-only")
        action = str(args.get("action") or "status").lower().strip()
        user = ctx.user_id
        if action == "new":
            return games.new_game(user, str(args.get("game") or "tictactoe"))
        if action == "move":
            return games.move(user, str(args.get("move") or ""))
        if action == "quit":
            return games.quit_game(user)
        return games.status(user)

    async def _tool_now_playing(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("check listening stats")
        return await lastfm.now_playing()

    async def _tool_music_stats(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("check listening stats")
        kind = str(args.get("kind") or "artists").lower().strip()
        period = str(args.get("period") or "7day").strip()
        try:
            limit = _int_arg(args, "limit", 10, 1, 20)
        except (TypeError, ValueError):
            limit = 10
        lines = await lastfm.top(kind, period, limit)
        if lines is None:
            return _error(
                "last.fm isn't configured or the lookup failed (LASTFM_API_KEY / LASTFM_USER)."
            )
        return "\n".join(f"• {line}" for line in lines) or "no scrobbles found."

    async def _tool_on_this_day(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raw = str(args.get("date") or "").strip()
        month = day = None
        if raw:
            try:
                month_str, day_str = raw.split("-", 1)
                month, day = int(month_str), int(day_str)
            except (ValueError, AttributeError):
                return _error("date must be MM-DD")
        events = await almanac.on_this_day(month, day)
        if not events:
            return _error("could not fetch on-this-day events.")
        return "\n".join(f"• {event['year']}: {event['text']}" for event in events)

    async def _tool_message_stats(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("read message stats")
        day = message_stats.parse_day(str(args.get("day") or "today"))
        if day is None:
            return _error("day must be today, yesterday, or YYYY-MM-DD")
        try:
            days = _int_arg(args, "days", message_stats.DEFAULT_DAYS, 1, message_stats.MAX_DAYS)
        except (TypeError, ValueError):
            days = message_stats.DEFAULT_DAYS
        return await message_stats.format_stats(day=day, days=days)

    async def _tool_get_weather(self, args: dict[str, Any], ctx: ToolContext) -> str:
        location = str(args.get("location") or "").strip()
        if not location and _need_private(ctx):
            # The configured home location is owner-private. A guest must ask
            # for an explicit place instead of getting the owner's city.
            loc_setting = ctx.db.kv_get("config:weather_location") if ctx.db else None
            location = str(loc_setting or self.settings.weather_default_location or "").strip()
        if not location:
            return _error("location is required")
        days = _int_arg(args, "days", 3, 1, 7)

        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": "chicen-nugget-bot"}) as http:
            geo = await http.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": location, "count": 1, "language": "en", "format": "json"},
            )
            geo.raise_for_status()
            results = (geo.json() or {}).get("results") or []
            if not results:
                return _error(f"could not find a place called {location!r}")
            place = results[0]
            forecast = await http.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,apparent_temperature,is_day,precipitation,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "timezone": "auto",
                    "forecast_days": days,
                },
            )
            forecast.raise_for_status()
            data = forecast.json()

        current = data.get("current") or {}
        daily = data.get("daily") or {}
        label = ", ".join(
            part for part in (place.get("name"), place.get("admin1"), place.get("country")) if part
        )
        lines = [
            f"weather for {label} ({place.get('timezone', 'local time')})",
            f"now: {current.get('temperature_2m')}°C (feels {current.get('apparent_temperature')}°C), "
            f"{WEATHER_CODES.get(current.get('weather_code'), 'unknown')}, "
            f"wind {current.get('wind_speed_10m')} km/h, precip {current.get('precipitation')} mm",
            "",
        ]
        for i, day in enumerate(daily.get("time") or []):
            code = _pick(daily.get("weather_code"), i)
            lines.append(
                f"{day}: {WEATHER_CODES.get(code, 'unknown')}, "
                f"{_pick(daily.get('temperature_2m_min'), i)}–"
                f"{_pick(daily.get('temperature_2m_max'), i)}°C, "
                f"rain {_pick(daily.get('precipitation_probability_max'), i)}%"
            )
        return "\n".join(lines)[:MAX_TOOL_RESULT]

    async def _tool_roll_dice(self, args: dict[str, Any], ctx: ToolContext) -> str:
        result = dice.roll(str(args.get("notation") or ""))
        if not result:
            return _error("invalid dice notation. try d20, 2d6+3, 4d8-1 or coin.")
        return f"{result.notation}: {result.breakdown} = *{result.total}* (rolled {len(result.rolls)}d{result.sides})"

    async def _tool_remind(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can create reminders")
        tz = tzinfo()
        kind = str(args.get("kind") or "reminder").lower().strip()
        if kind not in {"reminder", "timer", "alarm"}:
            kind = "reminder"
        raw_when = str(args.get("when") or "").strip()
        raw_text = str(args.get("text") or "").strip()

        parsed = None
        extracted_from_when = False
        if not raw_text:
            parsed = parse_when(raw_when, tz=tz, require_rest=True)
            if parsed:
                raw_text = parsed.rest
                extracted_from_when = True
        if not parsed:
            parsed = parse_when(raw_when, tz=tz, require_rest=False)
            if not parsed and raw_text:
                parsed = parse_when(f"{raw_when} {raw_text}", tz=tz, require_rest=True)
                if parsed:
                    raw_text = parsed.rest
                    extracted_from_when = True

        if not parsed:
            return _error("could not parse the time. try 10m, tomorrow 09:00, tomorrow 12am, daily 08:30 or weekly mon 18:00.")

        text = re.sub(r"^(?:to|that)\s+", "", raw_text, flags=re.IGNORECASE).strip() if extracted_from_when else raw_text
        text = text or raw_text
        if not text:
            return _error("the reminder needs some text")

        target_arg = str(args.get("target") or "dm").strip()
        if target_arg.lower() in {"dm", "me", ""}:
            target = dm_target(ctx.user_id)
        else:
            target_id = await self._resolve_channel(ctx, target_arg)
            if not target_id:
                return _error(f"could not resolve channel {target_arg!r}")
            target = target_id

        reminder = create_reminder(
            ctx.db,
            self.settings,
            user_id=ctx.user_id,
            target=target,
            parsed=parsed,
            text=text,
            tz=tz,
            kind=kind,
        )
        if not reminder:
            return _error("reminder limit reached; cancel some first")
        return confirmation_text(reminder, tz, target, kind=kind)

    async def _tool_timer(self, args: dict[str, Any], ctx: ToolContext) -> str:
        duration = str(args.get("duration") or "").strip()
        if not duration:
            return _error("duration is required, e.g. '10m' or '90s'")
        label = str(args.get("label") or "timer").strip() or "timer"
        return await self._tool_remind(
            {"when": duration, "text": label, "target": "dm", "kind": "timer"},
            ctx,
        )

    async def _tool_alarm(self, args: dict[str, Any], ctx: ToolContext) -> str:
        time_raw = str(args.get("time") or "").strip()
        if not time_raw:
            return _error("time is required, e.g. '07:30'")
        repeat = str(args.get("repeat") or "daily").lower().strip()
        label = str(args.get("label") or "alarm").strip() or "alarm"
        if repeat == "weekly":
            day = str(args.get("day") or "").strip().lower()
            if not day:
                return _error("weekly alarms need a day, e.g. mon or friday")
            when = f"weekly {day} {time_raw}"
        else:
            when = f"daily {time_raw}"
        return await self._tool_remind(
            {"when": when, "text": label, "target": "dm", "kind": "alarm"},
            ctx,
        )

    async def _tool_list_reminders(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can list all reminders")
        all_users_flag = bool(args.get("all"))
        rows = ctx.db.list_reminders(None if all_users_flag else ctx.user_id)
        if not rows:
            return "no active reminders."
        tz = tzinfo()
        return "\n".join(reminder_line(row, tz) for row in rows[:30])

    async def _tool_cancel_reminder(self, args: dict[str, Any], ctx: ToolContext) -> str:
        try:
            reminder_id = _int_arg(args, "id", 0, 0, 2**31 - 1)
        except (TypeError, ValueError):
            return _error("id must be a number")
        reminder = ctx.db.reminder(reminder_id)
        if not reminder:
            return _error(f"no reminder #{reminder_id}")
        if not (ctx.is_admin or reminder["user_id"] == ctx.user_id):
            return _error("you can only cancel your own reminders")
        if reminder["done"]:
            return _error(f"reminder #{reminder_id} is already done")
        ctx.db.cancel_reminder(reminder_id)
        return f"cancelled reminder #{reminder_id}."

    async def _tool_search_slack(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("search slack")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        try:
            count = _int_arg(args, "count", 10, 1, 20)
        except (TypeError, ValueError):
            count = 10
        kind = str(args.get("kind") or "messages").lower().strip()
        if kind not in {"messages", "files", "all"}:
            kind = "messages"
        channel_value = str(args.get("channel") or "").strip()
        if not channel_value:
            in_channel = re.search(r"\bin:(#?[A-Za-z0-9_\-.]+)", query, re.IGNORECASE)
            if in_channel:
                channel_value = in_channel.group(1)

        async def scan_channel_history() -> list[dict[str, Any]]:
            """Slack search misses some messages (bot posts, exact ids); scan recent history."""
            if not channel_value:
                return []
            channel_id = await self._resolve_channel(ctx, channel_value)
            if not channel_id:
                return []
            needle = re.sub(r"\b(?:in|from|before|after|during|with|has|is):\S+", " ", query.lower())
            tokens = [token for token in re.split(r"\s+", needle) if len(token) >= 2] or [query.lower()]
            clients = []
            primary = (
                ctx.user_client
                if channel_id.startswith("D") and ctx.user_client
                else ctx.client
            )
            for candidate in (primary, ctx.user_client, ctx.bot_client):
                if candidate is not None and candidate not in clients:
                    clients.append(candidate)
            for client in clients:
                found: list[dict[str, Any]] = []
                latest: str | None = None
                try:
                    for _ in range(3):
                        kwargs: dict[str, Any] = {"channel": channel_id, "limit": 200}
                        if latest:
                            kwargs.update(latest=latest, inclusive=False)
                        response = await client.conversations_history(**kwargs)
                        messages = response.get("messages") or []
                        for message in messages:
                            text = (message.get("text") or "")
                            haystack = text.lower()
                            if text and all(token in haystack for token in tokens):
                                found.append(
                                    {
                                        "text": text[:800],
                                        "user": message.get("user") or message.get("bot_id"),
                                        "channel": channel_value.lstrip("#"),
                                        "channel_id": channel_id,
                                        "ts": message.get("ts"),
                                    }
                                )
                                if len(found) >= count:
                                    return found
                        if not response.get("has_more") or not messages:
                            break
                        latest = messages[-1].get("ts")
                        if not latest:
                            break
                except Exception as exc:  # noqa: BLE001 - try the next client
                    logger.info("slack history scan failed: %s", error_code(exc))
                    continue
                if found:
                    return found
                return []
            return []

        def message_rows(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
            rows = []
            for match in matches[:count]:
                channel = match.get("channel")
                if isinstance(channel, dict):
                    channel_name = channel.get("name")
                    channel_id = channel.get("id")
                else:
                    channel_name = channel
                    channel_id = match.get("channel_id")
                rows.append(
                    {
                        "text": (match.get("text") or "")[:800],
                        "user": match.get("user"),
                        "username": match.get("username"),
                        "channel": channel_name,
                        "channel_id": channel_id,
                        "permalink": match.get("permalink"),
                        "ts": match.get("ts"),
                    }
                )
            return rows

        def file_rows(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                {
                    "name": match.get("name") or match.get("title"),
                    "title": match.get("title"),
                    "filetype": match.get("filetype"),
                    "user": match.get("user"),
                    "size": match.get("size"),
                    "permalink": match.get("permalink"),
                    "created": match.get("created"),
                }
                for match in matches[:count]
            ]

        if ctx.user_client is not None:
            try:
                if kind == "files":
                    response = await ctx.user_client.search_files(
                        query=query, count=count
                    )
                    files = (((response.get("files") or {}).get("matches")) or [])
                    if not files:
                        return "no slack files matched that search."
                    return _json({"files": file_rows(files)})
                if kind == "all":
                    response = await ctx.user_client.search_all(
                        query=query, count=count
                    )
                    messages = (((response.get("messages") or {}).get("matches")) or [])
                    files = (((response.get("files") or {}).get("matches")) or [])
                    if not messages and not files and channel_value:
                        messages = await scan_channel_history()
                    if not messages and not files:
                        return "no slack messages or files matched that search."
                    return _json(
                        {
                            "messages": message_rows(messages),
                            "files": file_rows(files),
                        }
                    )
                response = await ctx.user_client.search_messages(
                    query=query, count=count, sort="timestamp", sort_dir="desc"
                )
                matches = (((response.get("messages") or {}).get("matches")) or [])
                if matches:
                    return _json(message_rows(matches))
            except Exception as exc:  # noqa: BLE001
                logger.info("slack search failed: %s", error_code(exc))

        # Workspace search missed it: look at the named channel's recent history.
        # This catches bot-posted messages and exact ids that Slack search skips.
        scanned = await scan_channel_history()
        if scanned:
            return _json(
                {
                    "source": f"recent history scan of {channel_value.lstrip('#')}",
                    "messages": message_rows(scanned),
                }
            )

        # No user session or Slack search unavailable: search what the bot has
        # stored locally. This only covers conversations the bot was part of.
        rows = ctx.db.search_messages(query, count)
        if not rows:
            where = (
                f" in #{channel_value.lstrip('#')} (scanned recent history)"
                if channel_value
                else ""
            )
            return (
                f"no slack results for {query!r}{where}. full workspace search needs "
                "the Boi user session (SLACK_USER_TOKEN); local history has no match either."
            )
        return _json(
            {
                "source": "local history (bot conversations only)",
                "messages": [
                    {
                        "conversation": row.get("conversation"),
                        "user": row.get("user_id"),
                        "text": (row.get("text") or "")[:800],
                        "created_at": row.get("created_at"),
                    }
                    for row in rows
                ],
            }
        )

    async def _tool_lookup_user(self, args: dict[str, Any], ctx: ToolContext) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        client = ctx.bot_client or ctx.client
        q_lower = query.lower()
        include_email = _need_owner(ctx)
        if q_lower in {"me", "myself", "self"} and ctx.user_id:
            user = await user_info(client, ctx.user_id)
            return _json(self._user_summary(user, include_email=True)) if user else _error("no user with that id")
        if q_lower == "owner" and ctx.settings.owner_user_id:
            user = await user_info(client, ctx.settings.owner_user_id)
            return _json(self._user_summary(user, include_email=include_email)) if user else _error("no user with that id")
        user_id = extract_id(query, "@")
        if user_id:
            user = await user_info(client, user_id)
            return _json(self._user_summary(user, include_email=include_email)) if user else _error("no user with that id")
        if include_email and "@" in query and "." in query:
            try:
                response = await client.users_lookupByEmail(email=query)
                user = response.get("user")
                return _json(self._user_summary(user, include_email=True)) if user else _error("no user with that email")
            except Exception:  # noqa: BLE001 - fall through to a name search
                pass
        needle = query.lstrip("@").lower()
        matches = []
        for user in await all_users(client):
            profile = user.get("profile") or {}
            haystack = " ".join(
                str(value or "")
                for value in (
                    user.get("id"),
                    user.get("name"),
                    user.get("real_name"),
                    profile.get("display_name"),
                    profile.get("real_name"),
                    profile.get("email") if include_email else "",
                )
            ).lower()
            if needle in haystack:
                matches.append(self._user_summary(user, include_email=include_email))
        if not matches:
            return "no users matched that."
        return _json(matches[:8])

    async def _resolve_single_user(
        self, query: str, ctx: ToolContext
    ) -> tuple[str, str]:
        """Resolve one user query to (user_id, error)."""
        # Reuse the normal lookup so ids, @mentions, emails and names all mean
        # the same thing here as they do in lookup_user.
        payload = _tool_json(await self._tool_lookup_user({"query": query}, ctx))
        if isinstance(payload, dict):
            if payload.get("error"):
                return "", str(payload["error"])
            candidates = [payload]
        elif isinstance(payload, list):
            candidates = [item for item in payload if isinstance(item, dict)]
        else:
            return "", "that user lookup failed"
        if not candidates:
            return "", "no users matched that."
        if len(candidates) > 1:
            options = ", ".join(str(item.get("id")) for item in candidates[:5])
            return "", f"multiple users matched ({options}); use an id or @mention"
        return str(candidates[0].get("id") or ""), ""

    @staticmethod
    def _image_files_on_message(
        message: Any, *, allow_svg: bool = False
    ) -> list[dict[str, Any]]:
        if not isinstance(message, dict):
            return []
        return [
            file
            for file in message.get("files") or []
            if isinstance(file, dict)
            and str(file.get("mimetype") or "").startswith("image/")
            and (allow_svg or "svg" not in str(file.get("mimetype") or ""))
        ]

    async def _download_reference_slack_file(
        self, file: dict[str, Any], ctx: ToolContext, *, allow_svg: bool = False
    ) -> tuple[bytes, str]:
        from bot.features import ai_commands

        url = str(file.get("url_private_download") or file.get("url_private") or "")
        if not url or not is_slack_file_url(url):
            raise ValueError("that Slack file has no downloadable image link")
        limit = ai_commands.MAX_REFERENCE_IMAGE_BYTES
        try:
            declared = int(file.get("size") or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > limit:
            raise ValueError("that image is too large to edit (max 8MB)")
        cookie = getattr(ctx.settings, "slack_user_cookie", None) or getattr(
            ctx.settings, "slack_web_cookie", None
        )
        tokens: list[str] = []
        for client in (
            ctx.client,
            ctx.bot_client,
            ctx.user_client,
        ):
            raw_token = getattr(client, "token", None)
            if isinstance(raw_token, str) and raw_token and raw_token not in tokens:
                tokens.append(raw_token)
        configured = str(getattr(ctx.settings, "slack_bot_token", "") or "")
        if configured and configured not in tokens:
            tokens.insert(0, configured)
        auth_attempts: list[dict[str, str]] = []
        for token in tokens:
            for headers in _slack_file_auth(token, cookie):
                if headers not in auth_attempts:
                    auth_attempts.append(headers)
        if not tokens and cookie:
            auth_attempts = _slack_file_auth(None, cookie)
        last_error = ""
        label = str(file.get("name") or "that Slack image")
        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            event_hooks={"request": [slack_host_filter]},
        ) as http:
            for headers in auth_attempts:
                try:
                    status, content, _ = await _download_capped(
                        http, url, limit, headers=headers
                    )
                except Exception as exc:  # noqa: BLE001
                    last_error = redact_error(str(exc), 160)
                    logger.warning(
                        "reference image download failed: %s", last_error
                    )
                    continue
                if status == 200 and content is None:
                    raise ValueError("that image is too large to edit (max 8MB)")
                if status != 200 or not content:
                    last_error = f"HTTP {status}"
                    continue
                mime = _sniff_image_mime(content)
                if mime is None and allow_svg and image_overlay.looks_like_svg(content):
                    try:
                        image_overlay.validate_svg(content)
                    except image_overlay.OverlayError as exc:
                        last_error = str(exc)
                        continue
                    return content, "image/svg+xml"
                if mime is None:
                    # Could be Slack's HTML login page for this auth attempt;
                    # try the next credential (for example the cookie) first.
                    last_error = (
                        f"{label} isn't a png, jpeg, gif, webp"
                        + (" or svg" if allow_svg else "")
                        + " image"
                    )
                    continue
                return content, mime
        raise ValueError(last_error or "couldn't download that Slack image")

    async def _reference_from_slack_file(
        self, file_id: str, ctx: ToolContext, *, allow_svg: bool = False
    ) -> tuple[bytes, str]:
        clients: list[Any] = []
        for candidate in (ctx.bot_client, ctx.client, ctx.user_client):
            if candidate is not None and candidate not in clients:
                clients.append(candidate)
        last_error = ""
        verification_error = ""
        for client in clients:
            try:
                response = await client.files_info(file=file_id)
            except Exception as exc:  # noqa: BLE001
                last_error = f"couldn't look up Slack file {file_id}: {redact_error(str(exc), 160)}"
                continue
            file = response.get("file") if hasattr(response, "get") else None
            if not isinstance(file, dict):
                last_error = f"couldn't find Slack file {file_id}"
                continue
            channels: set[str] = set()
            for key in ("channels", "groups", "ims", "mpims"):
                channels.update(
                    item for item in (file.get(key) or []) if isinstance(item, str)
                )
            if not ctx.channel_id or ctx.channel_id not in channels:
                verification_error = (
                    "that Slack file isn't shared in this conversation, or its channel "
                    "couldn't be verified"
                )
                continue
            mimetype = str(file.get("mimetype") or "")
            if mimetype and not mimetype.startswith("image/"):
                raise ValueError("that Slack file isn't an image")
            return await self._download_reference_slack_file(
                file, ctx, allow_svg=allow_svg
            )
        if verification_error:
            raise ValueError(verification_error)
        raise ValueError(last_error or f"couldn't find Slack file {file_id}")

    async def _reference_from_avatar(
        self, query: str, ctx: ToolContext, *, allow_svg: bool = False
    ) -> tuple[bytes, str]:
        from bot.features import ai_commands

        user_id, lookup_error = await self._resolve_single_user(query, ctx)
        if lookup_error:
            raise ValueError(lookup_error)
        client = ctx.bot_client or ctx.client
        user = await user_info(client, user_id)
        if not user:
            raise ValueError(f"couldn't find <@{user_id}>'s Slack profile")
        profile = user.get("profile") or {}
        url = _profile_avatar(profile, size=512)
        if not url:
            raise ValueError(f"<@{user_id}> has no profile picture set")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("slack returned an invalid profile picture url")
        try:
            async with public_http(timeout=15, follow_redirects=True) as http:
                status, content, _ = await _download_capped(
                    http, url, ai_commands.MAX_REFERENCE_IMAGE_BYTES
                )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"couldn't download <@{user_id}>'s profile picture: "
                f"{redact_error(str(exc), 160)}"
            ) from exc
        if status == 200 and content is None:
            raise ValueError("that profile picture is too large to edit (max 8MB)")
        if status != 200 or not content:
            raise ValueError(
                f"couldn't download <@{user_id}>'s profile picture (HTTP {status})"
            )
        mime = _sniff_image_mime(content)
        if mime is None and allow_svg and image_overlay.looks_like_svg(content):
            try:
                image_overlay.validate_svg(content)
            except image_overlay.OverlayError as exc:
                raise ValueError(str(exc)) from exc
            return content, "image/svg+xml"
        if mime is None:
            raise ValueError(
                f"<@{user_id}>'s profile picture isn't a png, jpeg, gif, webp"
                + (" or svg" if allow_svg else "")
                + " image"
            )
        return content, mime

    async def _reference_from_attached(
        self, ctx: ToolContext, *, allow_svg: bool = False
    ) -> tuple[bytes, str]:
        channel = ctx.channel_id
        if not channel:
            raise ValueError("no channel or dm context to find an attached image in")
        clients: list[Any] = []
        for candidate in (ctx.bot_client, ctx.client, ctx.user_client):
            if candidate is not None and candidate not in clients:
                clients.append(candidate)
        files = await emoji_upload.find_source_files(
            clients, channel, ctx.message_ts, ctx.thread_ts
        )
        if not files and allow_svg:
            # find_source_files skips SVG; check the triggering message/root too.
            for ts in dict.fromkeys(
                ts for ts in (ctx.message_ts, ctx.thread_ts) if ts
            ):
                for client in clients:
                    try:
                        result = await client.conversations_history(
                            channel=channel,
                            latest=ts,
                            oldest=ts,
                            inclusive=True,
                            limit=1,
                        )
                    except Exception:  # noqa: BLE001
                        continue
                    raw_messages = (
                        result.get("messages") if hasattr(result, "get") else []
                    )
                    messages = (
                        [
                            message
                            for message in raw_messages
                            if isinstance(message, dict)
                        ]
                        if isinstance(raw_messages, list)
                        else []
                    )
                    for message in messages:
                        if str(message.get("ts")) != str(ts):
                            continue
                        found = self._image_files_on_message(
                            message, allow_svg=True
                        )
                        if found:
                            files = found
                            break
                    if files:
                        break
                if files:
                    break
        if not files and ctx.thread_ts:
            for client in clients:
                cursor: str | None = None
                seen_cursors: set[str] = set()
                scanned = 0
                best_ts = float("-inf")
                while scanned < 2000:
                    kwargs: dict[str, Any] = {
                        "channel": channel,
                        "ts": ctx.thread_ts,
                        "limit": 200,
                    }
                    if cursor:
                        kwargs["cursor"] = cursor
                    try:
                        result = await client.conversations_replies(**kwargs)
                    except Exception:  # noqa: BLE001
                        break
                    raw_messages = (
                        result.get("messages") if hasattr(result, "get") else []
                    )
                    messages = (
                        [message for message in raw_messages if isinstance(message, dict)]
                        if isinstance(raw_messages, list)
                        else []
                    )
                    scanned += len(messages)
                    for message in messages:
                        try:
                            message_ts = float(message.get("ts") or 0)
                        except (TypeError, ValueError):
                            message_ts = 0.0
                        found = self._image_files_on_message(
                            message, allow_svg=allow_svg
                        )
                        if found and message_ts >= best_ts:
                            files = found
                            best_ts = message_ts
                    next_cursor = ((result.get("response_metadata") or {}).get("next_cursor")) if hasattr(result, "get") else None
                    if not next_cursor or next_cursor in seen_cursors:
                        break
                    seen_cursors.add(next_cursor)
                    cursor = str(next_cursor)
                if files:
                    break
        if not files:
            raise ValueError(
                "no image is attached to this message or thread; pass 'me' or "
                "'@name' for a profile picture, a Slack file id, or an image URL"
            )
        return await self._download_reference_slack_file(
            dict(files[0]), ctx, allow_svg=allow_svg
        )

    @staticmethod
    def _slack_file_id_from_url(url: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        if host != "slack.com" and not host.endswith(".slack.com"):
            return ""
        match = re.search(r"\b(F[A-Z0-9]{6,})\b", url)
        return match.group(1) if match else ""

    async def _reference_from_url(
        self, url: str, ctx: ToolContext, *, allow_svg: bool = False
    ) -> tuple[bytes, str]:
        from bot.features import ai_commands

        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("that image link isn't a valid http(s) URL")
        try:
            async with public_http(timeout=20, follow_redirects=True) as http:
                status, content, _ = await _download_capped(
                    http, url, ai_commands.MAX_REFERENCE_IMAGE_BYTES
                )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"couldn't download that image: {redact_error(str(exc), 160)}"
            ) from exc
        if status == 200 and content is None:
            raise ValueError("that image is too large to edit (max 8MB)")
        if status != 200 or not content:
            raise ValueError(f"couldn't download that image (HTTP {status})")
        mime = _sniff_image_mime(content)
        if mime is None and allow_svg and image_overlay.looks_like_svg(content):
            try:
                image_overlay.validate_svg(content)
            except image_overlay.OverlayError as exc:
                raise ValueError(str(exc)) from exc
            return content, "image/svg+xml"
        if mime is None:
            raise ValueError(
                "that image isn't a png, jpeg, gif, webp"
                + (" or svg" if allow_svg else "")
                + " image"
            )
        return content, mime

    async def _resolve_reference_image(
        self,
        raw: Any,
        ctx: ToolContext,
        *,
        allow_svg: bool = False,
        field: str = "reference_images",
    ) -> tuple[bytes, str]:
        if not isinstance(raw, str):
            raise ValueError(f"{field} entries must be strings")
        entry = raw.strip()
        if not entry:
            raise ValueError(f"{field} entries can't be empty")
        if len(entry) > 2000:
            raise ValueError("that reference image value is too long")
        low = entry.lower()
        if low in _ATTACHED_IMAGE_REFS:
            return await self._reference_from_attached(ctx, allow_svg=allow_svg)
        if low in {"pfp", "avatar"}:
            return await self._reference_from_avatar(
                "me", ctx, allow_svg=allow_svg
            )
        if low.startswith(("pfp:", "avatar:")):
            query = entry.split(":", 1)[1].strip() or "me"
            return await self._reference_from_avatar(
                query, ctx, allow_svg=allow_svg
            )
        if re.fullmatch(r"[Ff][A-Z0-9]{6,}", entry):
            return await self._reference_from_slack_file(
                entry.upper(), ctx, allow_svg=allow_svg
            )
        if entry.startswith(("http://", "https://")):
            file_id = self._slack_file_id_from_url(entry)
            if file_id:
                return await self._reference_from_slack_file(
                    file_id, ctx, allow_svg=allow_svg
                )
            return await self._reference_from_url(
                entry, ctx, allow_svg=allow_svg
            )
        # @mention, me/owner, a user id, or a name all mean "their pfp".
        return await self._reference_from_avatar(
            entry, ctx, allow_svg=allow_svg
        )

    async def _resolve_overlay_source(
        self, raw: str, ctx: ToolContext
    ) -> tuple[bytes, str, str]:
        entry = raw.strip()
        if _looks_like_emoji_target(entry):
            clients = [
                client
                for client in (ctx.client, ctx.bot_client, ctx.user_client)
                if client is not None
            ]
            try:
                artifact = await emoji_export.export_emoji(
                    entry,
                    clients,
                    size=512,
                    team_id=runtime.team_id,
                )
            except emoji_export.EmojiExportError as exc:
                raise ValueError(str(exc)) from exc
            return artifact.png, "image/png", f":{artifact.name}:"
        content, mime = await self._resolve_reference_image(
            entry, ctx, allow_svg=True, field="overlay"
        )
        return content, mime, "image"

    async def _tool_fetch_user_avatar(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can fetch profile pictures")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")

        user_id, lookup_error = await self._resolve_single_user(query, ctx)
        if lookup_error:
            return _error(lookup_error)
        client = ctx.bot_client or ctx.client
        user = await user_info(client, user_id)
        if not user:
            return _error("no user with that id")
        profile = user.get("profile") or {}
        url = _profile_avatar(profile, size=512)
        if not url:
            return _error(f"<@{user_id}> has no profile picture set")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return _error("slack returned an invalid profile picture url")

        try:
            async with public_http(
                timeout=15,
                follow_redirects=True,
            ) as http:
                status, content, _ = await _download_capped(
                    http, url, 5 * 1024 * 1024
                )
        except Exception as exc:  # noqa: BLE001
            return _error(f"couldn't download that profile picture: {redact_error(str(exc), 160)}")
        if status != 200 or not content:
            return _error(f"couldn't download that profile picture (HTTP {status})")
        mime = _sniff_image_mime(content)
        if mime is None:
            return _error("the profile picture wasn't a readable image")
        ext = {
            "image/png": "png",
            "image/jpeg": "jpg",
            "image/gif": "gif",
            "image/webp": "webp",
        }[mime]
        if not ctx.channel_id:
            return _error("no channel or dm context to post the picture to")

        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=content,
                filename=f"{user_id}-pfp.{ext}",
                initial_comment=f"<@{user_id}>'s pfp",
            )
            if ctx.message_ts:
                await react(
                    ctx.client,
                    ctx.channel_id,
                    ctx.message_ts,
                    "white_check_mark",
                )
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload the profile picture: {redact_error(str(exc), 160)}")
        return (
            f"posted <@{user_id}>'s profile picture in the conversation and marked "
            "the request with a checkmark. the image and checkmark are already "
            "delivered; do not post a separate confirmation or the image again. "
            "output exactly [NO_REPLY] unless they asked a separate question."
        )

    def _user_summary(
        self, user: dict[str, Any] | None, *, include_email: bool = False
    ) -> dict[str, Any]:
        if not user:
            return {}
        profile = user.get("profile") or {}
        summary = {
            "id": user.get("id"),
            "name": user.get("name"),
            "real_name": user.get("real_name"),
            "display_name": profile.get("display_name"),
            "title": profile.get("title"),
            "avatar": _profile_avatar(profile, size=192),
            "is_bot": user.get("is_bot"),
            "tz": user.get("tz"),
            "deleted": user.get("deleted"),
        }
        if include_email:
            summary["email"] = profile.get("email")
        return summary

    async def _tool_lookup_channel(self, args: dict[str, Any], ctx: ToolContext) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        # Private channels the bot is a member of are not workspace directory
        # data: a guest must not be able to enumerate their names or topics.
        can_see_private = _need_owner(ctx)
        channel_id = extract_id(query, "#")
        if channel_id:
            info = await channel_info(ctx.client, channel_id)
            if info and not can_see_private and info.get("is_private"):
                return _error("no channel with that id")
            return _json(self._channel_summary(info)) if info else _error("no channel with that id")
        needle = query.lstrip("#").lower()
        matches = [
            self._channel_summary(channel)
            for channel in await all_channels(ctx.bot_client or ctx.client)
            if (can_see_private or not channel.get("is_private"))
            and (
                needle in str(channel.get("name", "")).lower()
                or needle == str(channel.get("id", "")).lower()
            )
        ]
        if not matches:
            return "no channels matched that."
        return _json(matches[:8])

    def _channel_summary(self, channel: dict[str, Any] | None) -> dict[str, Any]:
        if not channel:
            return {}
        return {
            "id": channel.get("id"),
            "name": channel.get("name"),
            "is_private": channel.get("is_private"),
            "is_archived": channel.get("is_archived"),
            "topic": ((channel.get("topic") or {}).get("value")),
            "purpose": ((channel.get("purpose") or {}).get("value")),
        }

    async def _post_route(self, ctx: ToolContext, as_user: bool) -> _PostRoute:
        """Resolve who a message is posted as.

        Default ``as_user`` mode mirrors how other Slack apps (e.g. pixl) do it:
        the bot app posts with ``username`` + ``icon_url`` taken from the owner's
        profile (``chat:write.customize``). That is a bot message wearing the
        owner's name and avatar, so Slack keeps the app badge. If the owner has
        also supplied their own user token, use it instead for a fully native
        post with no badge.
        """
        if not as_user:
            return _PostRoute(client=ctx.bot_client or ctx.client)
        if not ctx.is_owner:
            # Admins must never be able to speak with the owner's identity.
            return _PostRoute(error="only the owner can post as themselves (as_user=true)")
        if ctx.owner_client is not None:
            return _PostRoute(client=ctx.owner_client, native_owner=True)
        client = ctx.bot_client or ctx.client
        if client is None:
            return _PostRoute(error="slack client not available")
        scopes = await granted_scopes(client)
        if scopes is not None and "chat:write.customize" not in scopes:
            url = await app_manage_url(client)
            return _PostRoute(
                error=(
                    "slack is ignoring your name and avatar because this app was never "
                    "reinstalled after `chat:write.customize` was added. no personal token "
                    f"needed; reinstall it here: <{url}|app settings>."
                )
            )
        display = await user_display(client, ctx.settings.owner_user_id)
        if not display:
            return _PostRoute(
                error=(
                    "couldn't read your Slack profile, so i can't post under your name. "
                    "make sure `users:read` and `chat:write.customize` are on the app at "
                    "api.slack.com/apps, then reinstall it to the workspace."
                )
            )
        return _PostRoute(client=client, customize=display)

    async def _tool_get_channel_history(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("read channel history")
        channel_value = str(args.get("channel") or "here").strip()
        channel_id = await self._resolve_channel(ctx, channel_value)
        if not channel_id:
            return _error(f"could not resolve channel {channel_value!r}")
        try:
            limit = _int_arg(args, "limit", 30, 1, 100)
        except (TypeError, ValueError):
            limit = 30
        client = ctx.client
        if channel_id.startswith("D") and ctx.user_client and client is not ctx.user_client:
            client = ctx.user_client
        try:
            response = await client.conversations_history(channel=channel_id, limit=limit)
        except Exception as exc:  # noqa: BLE001
            alt = ctx.user_client if client is not ctx.user_client else (ctx.bot_client or ctx.client)
            if alt and alt is not client:
                try:
                    response = await alt.conversations_history(channel=channel_id, limit=limit)
                except Exception as exc2:  # noqa: BLE001
                    return _error(f"could not read channel: {error_code(exc2)}")
            else:
                return _error(f"could not read channel: {error_code(exc)}")
        tz = tzinfo()
        messages = []
        for message in reversed(response.get("messages") or []):
            if message.get("subtype") in {
                "channel_join",
                "channel_leave",
                "channel_topic",
                "channel_purpose",
            }:
                continue
            text = (message.get("text") or "").strip()
            if not text:
                continue
            try:
                when = datetime.fromtimestamp(float(message.get("ts")), tz).strftime("%a %H:%M")
            except (TypeError, ValueError, OSError):
                when = "?"
            messages.append(
                {
                    "when": when,
                    "user": message.get("user") or message.get("bot_id"),
                    "text": text[:800],
                    "ts": message.get("ts"),
                    "thread_ts": message.get("thread_ts"),
                }
            )
        if not messages:
            return "no recent messages in that channel."
        return _json({"channel": channel_id, "messages": messages})

    async def _ensure_actor_member(
        self, client: AsyncWebClient, channel_id: str, identity: str
    ) -> str | None:
        """Join a public channel when the acting identity is not a member.

        ``conversations.invite``/``conversations.kick`` fail with
        ``not_in_channel`` unless the acting account is already in the
        channel. Joining a public one first makes "add me to #channel" work
        even when the bot has not been invited there yet. Returns an error
        message when the action cannot proceed, otherwise ``None``.
        """
        info = await channel_info(client, channel_id)
        if not info or info.get("is_member"):
            return None
        if info.get("is_private"):
            return (
                f"{identity} isn't in that private channel, so it can't be "
                "managed; invite it first"
            )
        if info.get("is_archived"):
            return "that channel is archived"
        try:
            await client.conversations_join(channel=channel_id)
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
            if code == "already_in_channel":
                return None
            if code == "missing_scope":
                return f"{identity} is missing the scope needed to join channels"
            return f"could not join <#{channel_id}> first: {code}"
        return None

    async def _tool_manage_channel(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage channels")
        action = str(args.get("action") or "").lower().strip()
        if action == "list":
            channels = await all_channels(ctx.bot_client or ctx.client)
            return _json(
                [
                    {
                        **self._channel_summary(channel),
                        "is_member": bool(channel.get("is_member")),
                    }
                    for channel in channels[:100]
                ]
            )

        raw_channel = str(args.get("channel") or "").strip()
        if not raw_channel:
            return _error("channel is required")

        if action == "create":
            name = re.sub(r"[^a-z0-9_-]+", "-", raw_channel.lower()).strip("-")[:80]
            if not name:
                return _error("that channel name has no usable characters")
            try:
                response = await (ctx.bot_client or ctx.client).conversations_create(
                    name=name, is_private=bool(args.get("private", False))
                )
            except Exception as exc:  # noqa: BLE001
                return _error(f"could not create #{name}: {error_code(exc)}")
            channel = response.get("channel") or {}
            return _json(
                {
                    "created": channel.get("name"),
                    "channel_id": channel.get("id"),
                    "is_private": channel.get("is_private"),
                }
            )

        channel_id = await self._resolve_channel(
            ctx, raw_channel, include_archived=action == "unarchive"
        )
        if not channel_id:
            return _error(f"could not resolve channel {raw_channel!r}")

        if action == "info":
            info = await channel_info(ctx.bot_client or ctx.client, channel_id)
            if not info:
                return _error(f"could not read channel {raw_channel!r}")
            return _json(
                {
                    **self._channel_summary(info),
                    "is_member": bool(info.get("is_member")),
                    "num_members": info.get("num_members"),
                }
            )

        if action == "members":
            try:
                response = await (ctx.bot_client or ctx.client).conversations_members(
                    channel=channel_id, limit=100
                )
            except Exception as exc:  # noqa: BLE001
                return _error(f"could not list members: {error_code(exc)}")
            return _json(
                {
                    "channel": channel_id,
                    "members": response.get("members") or [],
                }
            )

        as_identity = str(args.get("as") or "bot").lower().strip()
        if as_identity == "boi":
            if not ctx.is_owner:
                return _error("only the owner can act as Boi")
            client = ctx.user_client
            if client is None:
                return _error("Boi's user session is not configured")
        else:
            client = ctx.bot_client or ctx.client
        if client is None:
            return _error("slack client not available")

        if action == "rename":
            raw_name = str(args.get("name") or "").strip()
            clean_name = re.sub(r"[^a-z0-9_-]+", "-", raw_name.lower()).strip("-")[:80]
            if not clean_name:
                return _error("name is required for action='rename'")
            try:
                await client.conversations_rename(channel=channel_id, name=clean_name)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error("i need the channel manage scope to rename channels")
                return _error(f"could not rename <#{channel_id}>: {code}")
            return f"renamed <#{channel_id}> to #{clean_name}."

        if action in {"archive", "unarchive"}:
            try:
                if action == "archive":
                    await client.conversations_archive(channel=channel_id)
                else:
                    await client.conversations_unarchive(channel=channel_id)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        f"i need the channel manage scope to {action} channels"
                    )
                return _error(f"could not {action} <#{channel_id}>: {code}")
            return f"{'archived' if action == 'archive' else 'unarchived'} <#{channel_id}>."

        if action == "set_topic":
            if "topic" not in args:
                return _error("topic is required for action='set_topic'")
            topic = str(args.get("topic") or "").strip()[:250]
            try:
                await client.conversations_setTopic(channel=channel_id, topic=topic)
            except Exception as exc:  # noqa: BLE001
                return _error(f"could not set topic: {error_code(exc)}")
            return f"set topic for <#{channel_id}>."

        if action == "set_purpose":
            if "purpose" not in args:
                return _error("purpose is required for action='set_purpose'")
            purpose = str(args.get("purpose") or "").strip()[:250]
            try:
                await client.conversations_setPurpose(
                    channel=channel_id, purpose=purpose
                )
            except Exception as exc:  # noqa: BLE001
                return _error(f"could not set purpose: {error_code(exc)}")
            return f"set purpose for <#{channel_id}>."

        if action == "invite":
            query = str(args.get("user") or "").strip()
            if not query:
                return _error("user is required for action='invite'")
            user = await self._find_user(ctx, query)
            if not user or not user.get("id"):
                return _error(f"could not find a user matching {query!r}")
            user_id = str(user["id"])
            member_error = await self._ensure_actor_member(
                client, channel_id, as_identity
            )
            if member_error:
                return _error(member_error)
            try:
                await client.conversations_invite(
                    channel=channel_id, users=user_id
                )
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "already_in_channel":
                    return f"<@{user_id}> is already in <#{channel_id}>."
                return _error(f"could not invite <@{user_id}>: {code}")
            return f"invited <@{user_id}> to <#{channel_id}>."

        if action in {"kick", "remove"}:
            query = str(args.get("user") or "").strip()
            if not query:
                return _error("user is required for action='kick'")
            user = await self._find_user(ctx, query)
            if not user or not user.get("id"):
                return _error(f"could not find a user matching {query!r}")
            user_id = str(user["id"])
            if user_id in {ctx.bot_user_id, ctx.assistant_user_id, ctx.user_id}:
                return _error("i won't kick myself or the person asking")
            if user_id == ctx.settings.owner_user_id:
                return _error("i won't kick the owner")
            member_error = await self._ensure_actor_member(
                client, channel_id, as_identity
            )
            if member_error:
                return _error(member_error)
            try:
                await client.conversations_kick(
                    channel=channel_id, user=user_id
                )
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "not_in_channel":
                    return f"<@{user_id}> isn't in <#{channel_id}>."
                if code == "cant_kick_self":
                    return _error("i can't kick that account")
                if code == "missing_scope":
                    return _error(
                        "i need `channels:manage` / `groups:write` and a reinstall to kick people"
                    )
                return _error(f"could not kick <@{user_id}>: {code}")
            return f"removed <@{user_id}> from <#{channel_id}>."

        if action in {"pin", "unpin"}:
            timestamp = str(args.get("timestamp") or "").strip()
            if not timestamp:
                return _error("timestamp is required for pin/unpin")
            try:
                if action == "pin":
                    await client.pins_add(channel=channel_id, timestamp=timestamp)
                else:
                    await client.pins_remove(channel=channel_id, timestamp=timestamp)
            except Exception as exc:  # noqa: BLE001
                return _error(f"could not {action} that message: {error_code(exc)}")
            return f"{'pinned' if action == 'pin' else 'unpinned'} message {timestamp} in <#{channel_id}>."

        if action == "join":
            info = await channel_info(ctx.bot_client or ctx.client, channel_id)
            if info and info.get("is_archived"):
                return _error("that channel is archived")
            if info and info.get("is_private") and not info.get("is_member"):
                return _error("can't join a private channel without an invite")
            try:
                await client.conversations_join(channel=channel_id)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "already_in_channel":
                    return f"already in <#{channel_id}> as {as_identity}."
                if code == "missing_scope":
                    return _error(
                        f"{as_identity} is missing the scope needed to join channels"
                    )
                return _error(f"could not join <#{channel_id}>: {code}")
            return f"joined <#{channel_id}> as {as_identity}."

        if action == "leave":
            try:
                await client.conversations_leave(channel=channel_id)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code in {"not_in_channel", "channel_not_found"}:
                    return f"{as_identity} wasn't in <#{channel_id}>."
                if code == "missing_scope":
                    return _error(
                        f"{as_identity} is missing the scope needed to leave channels"
                    )
                return _error(f"could not leave <#{channel_id}>: {code}")
            return f"left <#{channel_id}> as {as_identity}."

        return _error(f"unknown action: {action}")

    async def _tool_send_dm(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can send direct messages")
        query = str(args.get("user") or "").strip()
        text = str(args.get("text") or "").strip()
        as_user = bool(args.get("as_user", False))
        signature = args.get("signature") is not False
        if not query:
            return _error("which user?")
        if not text:
            return _error("message text is required")
        user = await self._find_user(ctx, query)
        if not user:
            return _error(f"could not find a user matching {query!r}")
        user_id = user.get("id")
        route = await self._post_route(ctx, as_user)
        if route.error or not route.client:
            return _error(route.error or "slack client not available")
        target_client = route.client
        target = user_id
        try:
            opened = await target_client.conversations_open(users=user_id)
            ch = opened.get("channel") if hasattr(opened, "get") else None
            dm_id = ch.get("id") if hasattr(ch, "get") else None
            if isinstance(dm_id, str) and dm_id.startswith("D"):
                target = dm_id
        except Exception as exc:  # noqa: BLE001 - fall back to posting with user_id directly
            logger.debug("conversations_open failed for %s: %s", user_id, error_code(exc))
        formatted = disarm_broadcasts(format_mrkdwn(text))
        blocks = None
        if as_user and signature:
            signature_text = _posted_by_signature(ctx)
            if "sent by <@" not in formatted.lower():
                blocks = _owner_message_blocks(formatted, signature_text)
                formatted = f"{formatted}\n\n{signature_text}"
        post_kwargs = dict(route.customize or {})
        if not as_user and not post_kwargs:
            post_kwargs.update(await boi_customization(route.client))
        if not await post(
            target_client,
            target,
            formatted,
            blocks=blocks,
            **post_kwargs,
        ):
            if route.customize:
                return _error(
                    "slack rejected the DM. if this is the first time, the app needs the "
                    "`chat:write.customize` scope and a reinstall."
                )
            return _error("slack rejected the DM")
        return f"sent a DM to <@{user_id}> as {_sender_label(route)}."

    async def _tool_dm_handoff(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """Move a request into the DM/control channel and run it there.

        DM-only tools refuse to run in channels, so the old flow made the user
        copy their request into a DM. Instead we open the private room, quote
        the request there, and start a real agent turn on it in the same
        conversation their thread replies will land in.
        """
        if not _need_owner(ctx):
            return _error("only the owner/admin can hand requests off to dms")
        from bot.config import dm_ai_allowed

        if not dm_ai_allowed(ctx.settings, ctx.user_id):
            return _error("DM AI access is disabled for this user")
        request = str(args.get("request") or "").strip()
        if not request:
            return _error("request is required")
        request = request[:3000]
        if ctx.is_dm:
            return _error("you're already in a private place; just do it here")
        if runtime.agent is None or not ctx.settings.ai_enabled:
            return _error("the agent isn't running, so a handoff would go nowhere")

        target = str(args.get("target") or "dm").strip().lower()
        client = ctx.bot_client or ctx.client
        from bot.features import control as control_channel
        from bot.features import dm_chats

        if target == "control":
            if not ctx.is_owner:
                return _error("only the owner can hand off to the control channel")
            channel = control_channel.control_channel_id(ctx.db, ctx.settings)
            if not channel:
                return _error(
                    "no control channel is set; use target='dm' or `/nugget control create`"
                )
            conversation = f"control:{channel}"
            where = f"<#{channel}>"
        elif target == "dm":
            channel = await dm_chats.bot_dm(client, ctx.user_id, "")
            if not channel:
                return _error("couldn't open a DM with you")
            conversation = ""
            where = "your dm"
        else:
            return _error("target must be 'dm' or 'control'")

        origin = f"<#{ctx.channel_id}>" if ctx.channel_id else "that chat"
        quoted = "\n".join(f">{escape_mrkdwn(line)}" for line in request.splitlines())
        header = (
            f"_handed off from {origin}:_\n{quoted}\n"
            "working on it here - replies in this thread keep going."
        )
        if target == "control":
            from bot.boi_delivery import post_as_boi

            response = await post_as_boi(client, channel, header)
        else:
            response = await post(client, channel, header)
        if response is None:
            return _error(f"couldn't post the handoff into {where}")
        root_ts = str(response.get("ts") or "")
        if not conversation:
            # Thread replies under the handoff post land in this conversation.
            conversation = (
                f"dm:{ctx.user_id}:{root_ts}"
                if getattr(ctx.settings, "dm_chats", True)
                else f"dm:{ctx.user_id}"
            )

        turn_text = f"[carried over from {origin}] {request}"

        async def _run() -> None:
            from bot.ai.turns import TURN_FAILED_OPERATOR, run_turn
            from bot.features.agent import _post_chunks
            from bot.features.progress import ProgressReporter, progress_enabled

            progress = ProgressReporter(
                client, channel, root_ts, enabled=progress_enabled(ctx.settings, ctx.db, "dm")
            )
            progress.start()
            try:
                try:
                    async with runtime.lock(conversation):
                        answer = await run_turn(
                            conversation,
                            runtime.agent.reply(
                                conversation=conversation,
                                user_id=ctx.user_id,
                                text=turn_text,
                                channel_id=channel,
                                thread_ts=root_ts,
                                is_dm=True,
                                trigger="dm",
                                public_veto=False,
                                safety_review=False,
                                client=client,
                                message_ts=root_ts,
                                progress=progress,
                            ),
                            user_id=ctx.user_id,
                            channel_id=channel,
                            thread_ts=root_ts,
                        )
                except asyncio.CancelledError:
                    logger.info("handoff turn cancelled in %s", conversation)
                    await post(client, channel, "_stopped._", thread_ts=root_ts)
                    raise
                except Exception:
                    logger.exception("dm handoff turn failed")
                    answer = TURN_FAILED_OPERATOR
                if answer and answer.strip() not in {"[NO_REPLY]", "NO_REPLY"}:
                    await _post_chunks(client, channel, answer, thread_ts=root_ts)
            finally:
                await progress.finish()

        asyncio.get_running_loop().create_task(_run())
        return (
            f"handed off: the request was quoted in {where} and the work started "
            "there. tell them it's running in the dm (one short line); do not "
            "repeat the request, and do not claim the task is finished."
        )

    async def _tool_nugget_fact(self, args: dict[str, Any], ctx: ToolContext) -> str:
        return random_fact()

    async def _tool_magic_8ball(self, args: dict[str, Any], ctx: ToolContext) -> str:
        question = str(args.get("question") or "").strip()[:200]
        answer = random.choice(EIGHT_BALL_ANSWERS)
        if question:
            return f"{question} -> *{answer}*"
        return f"*{answer}*"

    async def _find_user(self, ctx: ToolContext, query: str) -> dict[str, Any] | None:
        client = ctx.bot_client or ctx.client
        q_lower = query.strip().lower()
        if q_lower in {"me", "myself", "self"} and ctx.user_id:
            return await user_info(client, ctx.user_id)
        if q_lower == "owner" and ctx.settings.owner_user_id:
            return await user_info(client, ctx.settings.owner_user_id)
        user_id = extract_id(query, "@")
        if user_id:
            return await user_info(client, user_id)
        if "@" in query and "." in query:
            try:
                response = await client.users_lookupByEmail(email=query)
                return response.get("user")
            except Exception:  # noqa: BLE001 - fall through to a name search
                pass
        needle = query.lstrip("@").lower()
        for user in await all_users(client):
            profile = user.get("profile") or {}
            haystack = " ".join(
                str(value or "")
                for value in (
                    user.get("id"),
                    user.get("name"),
                    user.get("real_name"),
                    profile.get("display_name"),
                    profile.get("real_name"),
                    profile.get("email"),
                )
            ).lower()
            if needle in haystack:
                return user
        return None

    async def _tool_remember(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("store notes")
        text = str(args.get("text") or "").strip()
        if not text:
            return _error("nothing to remember")
        topic = _sanitize_topic(str(args.get("topic") or "general"))
        desc = str(args.get("description") or "").strip()

        note_id = ctx.db.add_note(ctx.user_id, f"[{topic}] {text}" if topic != "general" else text)

        notes_dir = _notes_dir(ctx.settings)
        note_file = notes_dir / f"{topic}.md"
        bullet = f"- {text}\n"

        if not note_file.exists():
            file_desc = desc or f"notes about {topic}"
            content = f"---\ndescription: {file_desc}\n---\n\n## {topic.title()}\n{bullet}"
            note_file.write_text(content, encoding="utf-8")
        else:
            existing = note_file.read_text(encoding="utf-8")
            if desc and existing.startswith("---"):
                existing = re.sub(
                    r"^description:.*$",
                    f"description: {desc}",
                    existing,
                    count=1,
                    flags=re.MULTILINE,
                )
            existing = existing.rstrip() + f"\n{bullet}"
            if len(existing) > MAX_NOTE_FILE_CHARS:
                # drop the oldest bullets until the file fits, keeping the header
                head, _, body = existing.partition("\n\n")
                bullets = [b for b in body.splitlines() if b.startswith("- ")]
                while bullets and len(head) + len("\n\n") + len("\n".join(bullets)) > MAX_NOTE_FILE_CHARS:
                    bullets.pop(0)
                existing = head + "\n\n" + "\n".join(bullets)
            note_file.write_text(existing, encoding="utf-8")

        return f"saved note #{note_id} to notes/{topic}.md."

    async def _tool_recall(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("search memory")
        topic_arg = str(args.get("topic") or "").strip()
        query = str(args.get("query") or "").strip()

        if topic_arg:
            topic = _sanitize_topic(topic_arg)
            note_file = _notes_dir(ctx.settings) / f"{topic}.md"
            if note_file.exists():
                content = _read_capped(note_file, MAX_NOTE_READ_CHARS)[:MAX_TOOL_RESULT]
                return f"content of notes/{topic}.md:\n{content}"
            return f"no note file found for topic '{topic}'."

        markdown_hits: list[str] = []
        if query:
            q_lower = query.lower()
            for f in _list_note_files(ctx.settings):
                try:
                    for line in _read_capped(f, MAX_NOTE_READ_CHARS).splitlines():
                        if q_lower in line.lower():
                            clean_line = line.strip()
                            if clean_line:
                                markdown_hits.append(f"notes/{f.name}: {clean_line}")
                except (OSError, UnicodeDecodeError) as exc:
                    logger.debug("failed searching note %s: %s", f.name, exc)
            notes = ctx.db.search_notes(query, 10)
            turns = ctx.db.search_messages(query, 10)
        else:
            notes = ctx.db.recent_notes(10)
            turns = []

        index = _notes_index(ctx.settings)
        payload = {
            "notes_files": [f"- notes/{item['file']}: {item['description']}" for item in index],
            "markdown_matches": markdown_hits[:15],
            "notes": [{"id": row["id"], "text": row["text"], "at": row["created_at"]} for row in notes],
            "conversations": [
                {
                    "conversation": row["conversation"],
                    "role": row["role"],
                    "text": row["text"][:600],
                    "at": row["created_at"],
                }
                for row in turns
            ],
        }
        if (
            not payload["notes_files"]
            and not payload["markdown_matches"]
            and not payload["notes"]
            and not payload["conversations"]
        ):
            return "nothing found in memory."
        return _json(payload)

    async def _tool_search_memory(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("search semantic memory")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        if runtime.agent is None or not runtime.agent.memory.enabled:
            return _error(
                "semantic memory is off. set AI_EMBEDDING_MODEL and restart."
            )
        try:
            limit = _int_arg(args, "limit", 8, 1, 20)
        except (TypeError, ValueError):
            limit = 8
        results = await runtime.agent.memory.search(ctx.db, query, limit)
        if not results:
            return await self._tool_recall({"query": query}, ctx)
        return _json(
            [
                {
                    "conversation": item.get("conversation"),
                    "role": item.get("role"),
                    "user": item.get("user_id"),
                    "text": (item.get("text") or "")[:800],
                    "at": item.get("created_at"),
                    "score": round(float(item.get("score") or 0), 4),
                }
                for item in results
            ]
        )

    async def _tool_forget(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("delete memory")
        note_id_raw = args.get("note_id")
        count_raw = args.get("count")
        query = str(args.get("query") or "").strip()
        topic_arg = str(args.get("topic") or "").strip()
        scope = str(args.get("scope") or "chat").strip().lower()
        if scope not in {"chat", "all"}:
            scope = "chat"

        if note_id_raw is None and count_raw is None and not query and not topic_arg:
            return _error("provide note_id, count, query, or topic to forget")

        count: int | None = None
        if count_raw is not None:
            try:
                count = int(count_raw)
            except (TypeError, ValueError):
                return _error(f"invalid count: {count_raw}")
            if count < 1 or count > 200:
                return _error("count must be between 1 and 200")

        conversation = _current_conversation(ctx)
        if (count is not None or (query and scope == "chat")) and not conversation:
            return _error("could not tell which chat this is; try again from a DM or thread")

        deleted_items: list[str] = []
        deleted_turns = False

        if note_id_raw is not None:
            try:
                nid = int(note_id_raw)
            except (ValueError, TypeError):
                return _error(f"invalid note_id: {note_id_raw}")
            note = ctx.db.get_note(nid)
            if note:
                raw_text = str(note["text"])
                match = re.match(r"^\[([a-zA-Z0-9_\-]+)\]\s*(.*)$", raw_text)
                if match:
                    note_topic, note_text = match.group(1), match.group(2)
                else:
                    note_topic, note_text = "general", raw_text
                ctx.db.delete_note(nid)
                deleted_items.append(f"note #{nid}")
                md_pruned = forget_note_bullet(
                    ctx.settings, note_topic, note_text
                )
                if md_pruned:
                    deleted_items.append(
                        f"{md_pruned} matching bullet lines from markdown notes"
                    )
            else:
                return _error(f"no note found with id #{nid}")

        if count is not None:
            removed = ctx.db.delete_recent_messages(
                conversation, count, exclude_newest_user=True
            )
            if removed:
                deleted_turns = True
                noun = "turn" if removed == 1 else "turns"
                deleted_items.append(f"{removed} recent stored {noun} from this chat")

        if topic_arg:
            topic = re.sub(r"[^a-zA-Z0-9_\-]", "", topic_arg.strip().lower())
            if not topic:
                return _error("topic must contain letters, numbers, _ or -")
            note_file = _notes_dir(ctx.settings) / f"{topic}.md"
            if note_file.exists():
                try:
                    note_file.unlink()
                    deleted_items.append("a notes file")
                except OSError as exc:
                    return _error(f"failed to delete notes/{topic}.md: {redact_error(str(exc), 160)}")
            note_count = ctx.db.delete_notes_for_topic(topic)
            if note_count:
                deleted_items.append(f"{note_count} database notes")

        if query:
            note_count = ctx.db.delete_notes_matching(query)
            if note_count:
                # Don't echo the forgotten text back into the reply/history.
                deleted_items.append(f"{note_count} database notes")
            md_pruned = prune_note_bullets(ctx.settings, query)
            if md_pruned:
                deleted_items.append(f"{md_pruned} bullet lines from markdown notes")
            turn_count = ctx.db.delete_messages_matching(
                query, conversation if scope == "chat" else None
            )
            if turn_count:
                deleted_turns = True
                where = "this chat" if scope == "chat" else "all saved chats"
                noun = "turn" if turn_count == 1 else "turns"
                deleted_items.append(f"{turn_count} stored {noun} from {where}")

        if not deleted_items:
            return "nothing found to forget."
        suffix = (
            " stored memory only; slack keeps its own copy of those messages."
            if deleted_turns
            else ""
        )
        return (
            f"forgot: {', '.join(deleted_items)}.{suffix} "
            "do not repeat the forgotten text or topic in your reply."
        )

    async def _spawn_target(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> tuple[str | None, str | None, str | None]:
        """Resolve where a spawned interactive message should land.

        Default is the current channel at its root (top-level), even when the
        request itself happened inside a thread. Pass ``thread=true`` to keep
        the widget in the current thread, or an explicit ``thread_ts``.
        """
        raw_channel = str(args.get("channel") or "here").strip()
        channel_id = await self._resolve_channel(ctx, raw_channel)
        if not channel_id:
            return None, None, f"could not resolve channel {raw_channel!r}"
        thread_ts = str(args.get("thread_ts") or "").strip() or None
        if thread_ts is None and bool(args.get("thread")):
            thread_ts = ctx.thread_ts
        return channel_id, thread_ts, None

    async def _post_spawn_message(
        self,
        ctx: ToolContext,
        channel_id: str,
        text: str,
        blocks: list[dict[str, Any]],
        *,
        thread_ts: str | None = None,
    ) -> dict[str, Any] | None:
        client = ctx.bot_client or ctx.client
        if client is None:
            return None
        display = await boi_customization(client)
        result = await post(
            client,
            channel_id,
            text,
            blocks=blocks,
            thread_ts=thread_ts,
            username=display.get("username"),
            icon_url=display.get("icon_url"),
        )
        if result is None and display:
            result = await post(
                client, channel_id, text, blocks=blocks, thread_ts=thread_ts
            )
        return result

    async def _tool_spawn_raffle(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn raffles")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        raffle_id = spawn.create_raffle(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            created_by=ctx.user_id,
        )
        payload = spawn.raffle_message(db, raffle_id)
        if payload is None:
            db.delete_raffle(raffle_id)
            return _error("could not create the raffle")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_raffle(raffle_id)
            return _error(
                "slack rejected the raffle. make sure the bot is in that channel."
            )
        db.set_raffle_message(raffle_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned raffle `#{raffle_id}` in {loc} (ts {result.get('ts')})."

    async def _tool_spawn_counter(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn counters")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        goal: int | None = None
        raw_goal = args.get("goal")
        if raw_goal is not None and str(raw_goal).strip() != "":
            try:
                goal = int(raw_goal)
            except (TypeError, ValueError):
                return _error("goal must be a whole number")
            if goal < 1 or goal > 1_000_000:
                return _error("goal must be between 1 and 1000000")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        counter_id = spawn.create_counter(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            goal=goal,
            created_by=ctx.user_id,
        )
        payload = spawn.counter_message(db, counter_id)
        if payload is None:
            db.delete_counter(counter_id)
            return _error("could not create the counter")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_counter(counter_id)
            return _error(
                "slack rejected the counter. make sure the bot is in that channel."
            )
        db.set_counter_message(counter_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned counter `#{counter_id}` in {loc} (ts {result.get('ts')})."

    async def _tool_spawn_suggestion_box(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn suggestion boxes")
        title = str(args.get("title") or "").strip() or "Suggestion box"
        if len(title) > 100:
            return _error("title must be 100 characters or fewer")
        prompt = str(args.get("prompt") or "").strip() or "Your suggestion"
        if len(prompt) > 200:
            return _error("prompt must be 200 characters or fewer")
        label = (
            str(args.get("label") or "").strip()
            or "send anonymous suggestion"
        )
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        description = str(args.get("description") or "").strip()
        if len(description) > 1000:
            return _error("description is too long (max 1000 chars)")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        destination = channel_id
        raw_destination = str(args.get("destination_channel") or "").strip()
        if raw_destination:
            resolved = await self._resolve_channel(ctx, raw_destination)
            if not resolved:
                return _error(
                    f"could not resolve destination channel {raw_destination!r}"
                )
            destination = resolved
        raw_text = str(args.get("text") or "").strip()
        message_text = disarm_broadcasts(format_mrkdwn(raw_text)) if raw_text else ""
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        fields = [
            {
                "label": prompt,
                "type": "long",
                "required": True,
                "placeholder": "your suggestion",
            }
        ]
        form_id = spawn.create_form(
            db,
            channel_id=channel_id,
            destination_channel_id=destination,
            title=title,
            description=description,
            message_text=message_text,
            button_label=label,
            fields=fields,
            anonymous=True,
            created_by=ctx.user_id,
        )
        payload = spawn.form_message(db, form_id)
        if payload is None:
            db.delete_form(form_id)
            return _error("could not create the suggestion box")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_form(form_id)
            return _error(
                "slack rejected the suggestion box. make sure the bot is in that channel."
            )
        db.set_form_message(form_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned suggestion box `#{form_id}` in {loc} (ts {result.get('ts')}); "
            f"anonymous suggestions go to <#{destination}>."
        )

    async def _tool_spawn_form_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn form buttons")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        if len(title) > 100:
            return _error("form title must be 100 characters or fewer")
        raw_fields = args.get("fields")
        if not isinstance(raw_fields, list) or not raw_fields:
            return _error("fields is required (1-5 form fields)")
        if len(raw_fields) > 5:
            return _error("a form can have at most 5 fields")
        fields: list[dict[str, Any]] = []
        for item in raw_fields:
            if not isinstance(item, dict):
                return _error("each field must be an object with a label")
            label = str(item.get("label") or "").strip()
            if not label:
                return _error("each field needs a label")
            if len(label) > 200:
                return _error("field labels must be 200 characters or fewer")
            field_type = str(item.get("type") or "short").strip().lower()
            if field_type not in {"short", "long"}:
                return _error("field type must be short or long")
            required = item.get("required", True)
            if isinstance(required, str):
                required = required.strip().lower() not in {"false", "0", "no", "off"}
            fields.append(
                {
                    "label": label,
                    "type": field_type,
                    "required": bool(required),
                    "placeholder": str(item.get("placeholder") or "").strip()[:150],
                }
            )
        label = str(args.get("label") or "").strip() or "open form"
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        description = str(args.get("description") or "").strip()
        if len(description) > 1000:
            return _error("form description is too long (max 1000 chars)")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        destination = channel_id
        raw_destination = str(args.get("destination_channel") or "").strip()
        if raw_destination:
            resolved = await self._resolve_channel(ctx, raw_destination)
            if not resolved:
                return _error(
                    f"could not resolve destination channel {raw_destination!r}"
                )
            destination = resolved
        raw_text = str(args.get("text") or "").strip()
        message_text = disarm_broadcasts(format_mrkdwn(raw_text)) if raw_text else ""
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        form_id = spawn.create_form(
            db,
            channel_id=channel_id,
            destination_channel_id=destination,
            title=title,
            description=description,
            message_text=message_text,
            button_label=label,
            fields=fields,
            anonymous=False,
            created_by=ctx.user_id,
        )
        payload = spawn.form_message(db, form_id)
        if payload is None:
            db.delete_form(form_id)
            return _error("could not create the form")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_form(form_id)
            return _error(
                "slack rejected the form button. make sure the bot is in that channel."
            )
        db.set_form_message(form_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned form button `#{form_id}` in {loc} (ts {result.get('ts')}); "
            f"submissions go to <#{destination}>."
        )

    async def _tool_spawn_claim_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn claim buttons")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        claim_id = spawn.create_claim_button(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            created_by=ctx.user_id,
        )
        payload = spawn.claim_button_message(db, claim_id)
        if payload is None:
            db.delete_claim_button(claim_id)
            return _error("could not create the claim button")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_claim_button(claim_id)
            return _error(
                "slack rejected the claim button. make sure the bot is in that channel."
            )
        db.set_claim_button_message(claim_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned claim button `#{claim_id}` in {loc} (ts {result.get('ts')})."

    async def _tool_spawn_shift_board(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn shift boards")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        raw_slots = args.get("slots")
        if not isinstance(raw_slots, list) or not raw_slots:
            return _error("slots is required (1-10 labeled slots)")
        if len(raw_slots) > 10:
            return _error("a shift board can have at most 10 slots")
        slots: list[dict[str, Any]] = []
        for item in raw_slots:
            if isinstance(item, dict):
                label = str(item.get("label") or "").strip()
                raw_capacity = item.get("capacity")
            else:
                label = str(item).strip()
                raw_capacity = None
            if not label:
                return _error("each slot needs a label")
            if len(label) > 80:
                return _error("slot labels must be 80 characters or fewer")
            capacity = 1
            if raw_capacity is not None and str(raw_capacity).strip() != "":
                try:
                    capacity = int(raw_capacity)
                except (TypeError, ValueError):
                    return _error("slot capacity must be a whole number")
                if capacity < 1 or capacity > 20:
                    return _error("slot capacity must be between 1 and 20")
            slots.append({"label": label, "capacity": capacity})
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        board_id = spawn.create_shift_board(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            slots=slots,
            created_by=ctx.user_id,
        )
        payload = spawn.shift_board_message(db, board_id)
        if payload is None:
            db.delete_shift_board(board_id)
            return _error("could not create the shift board")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_shift_board(board_id)
            return _error(
                "slack rejected the shift board. make sure the bot is in that channel."
            )
        db.set_shift_board_message(board_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned shift board `#{board_id}` with {len(slots)} slot(s) in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_spawn_signup(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn signups")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        capacity: int | None = None
        raw_capacity = args.get("capacity")
        if raw_capacity is not None and str(raw_capacity).strip() != "":
            try:
                capacity = int(raw_capacity)
            except (TypeError, ValueError):
                return _error("capacity must be a whole number")
            if capacity < 1 or capacity > 1000:
                return _error("capacity must be between 1 and 1000")
        waitlist = bool(args.get("waitlist", False))
        if isinstance(args.get("waitlist"), str):
            waitlist = str(args.get("waitlist")).strip().lower() not in {
                "false",
                "0",
                "no",
                "off",
            }
        if waitlist and capacity is None:
            return _error("waitlist requires a capacity")
        closes_at: float | None = None
        raw_closes = str(args.get("closes_at") or "").strip()
        if raw_closes:
            parsed = parse_when(raw_closes, tz=tzinfo(), require_rest=False)
            if parsed is None:
                return _error(
                    f"could not understand the close time {raw_closes!r}; "
                    "try 'in 24h' or 'tomorrow 09:00'"
                )
            closes_at = parsed.when.timestamp()
            if closes_at <= time.time():
                return _error("the close time is in the past")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        signup_id = spawn.create_signup(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            capacity=capacity,
            waitlist=waitlist,
            closes_at=closes_at,
            created_by=ctx.user_id,
        )
        payload = spawn.signup_message(db, signup_id)
        if payload is None:
            db.delete_signup(signup_id)
            return _error("could not create the signup")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_signup(signup_id)
            return _error(
                "slack rejected the signup. make sure the bot is in that channel."
            )
        db.set_signup_message(signup_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        cap = f", cap {capacity}" if capacity else ""
        if waitlist:
            cap += ", waitlist"
        return f"spawned signup `#{signup_id}` in {loc}{cap} (ts {result.get('ts')})."

    async def _tool_spawn_reminder_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn reminder buttons")
        reminder = str(args.get("reminder") or "").strip()
        when_text = str(args.get("when") or "").strip()
        if not reminder:
            return _error("reminder text is required")
        if len(reminder) > 1000:
            return _error("reminder text is too long (max 1000)")
        if not when_text:
            return _error("when is required")
        if parse_when(when_text, tz=tzinfo(), require_rest=False) is None:
            return _error(
                f"could not understand the reminder timing {when_text!r}; "
                "try 'in 24h' or 'tomorrow 09:00'"
            )
        label = str(args.get("label") or "").strip() or "remind me"
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        button_id = spawn.create_reminder_button(
            db,
            when_text=when_text,
            reminder_text=reminder,
            created_by=ctx.user_id,
        )
        raw_text = str(args.get("text") or "").strip()
        blocks: list[dict[str, Any]] = []
        if raw_text:
            formatted = disarm_broadcasts(format_mrkdwn(raw_text))
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
            )
            fallback = formatted
        else:
            fallback = escape_mrkdwn(label)
        blocks.extend(spawn.reminder_button_blocks(button_id, label))
        result = await self._post_spawn_message(
            ctx, channel_id, fallback, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_reminder_button(button_id)
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned a reminder button ({escape_mrkdwn(when_text)}) in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_manage_bans(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage bans")
        action = str(args.get("action") or "list").strip().lower()
        if action == "unban":
            action = "remove"
        if action == "ban":
            action = "add"
        if action not in {"list", "add", "remove"}:
            return _error("action must be list, add, or remove")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        if action == "list":
            return _json(
                [
                    {
                        "user_id": row.get("user_id"),
                        "reason": row.get("reason") or "",
                        "created_by": row.get("created_by") or "",
                        "created_at": row.get("created_at"),
                        "expires_at": row.get("expires_at"),
                    }
                    for row in db.bans()
                ]
            )
        query = str(args.get("user") or "").strip()
        if not query:
            return _error(f"user is required to {action} a ban")
        user = await self._find_user(ctx, query)
        if not user or not user.get("id"):
            return _error(f"could not find a user matching {query!r}")
        target = str(user["id"])
        if action == "remove":
            removed = db.remove_ban(target)
            if not removed:
                return _error(f"<@{target}> wasn't banned.")
            return f"unbanned <@{target}>."
        if target == ctx.settings.owner_user_id:
            return _error("i won't ban the owner")
        duration = str(args.get("duration") or "").strip()
        expires_at = None
        if duration and duration.lower() not in {"perm", "permanent", "forever"}:
            from bot.db import iso

            if not re.fullmatch(r"\d+(?:m|h|d|w)", duration, re.IGNORECASE):
                return _error(
                    f"duration must look like 90m, 12h, 7d, or perm (got {duration!r})"
                )
            parsed = parse_when(duration, tz=tzinfo(), require_rest=False)
            # Timestamps, not datetimes: same-zone comparison goes by the wall
            # clock and is wrong across the autumn change.
            if parsed is None or parsed.when.timestamp() <= datetime.now(tzinfo()).timestamp():
                return _error("that ban duration is not valid; use 90m, 12h, 7d, or perm")
            expires_at = iso(parsed.when)
        reason = str(args.get("reason") or "").strip()[:500]
        db.add_ban(target, reason=reason, created_by=ctx.user_id, expires_at=expires_at)
        suffix = f" for {duration}" if duration else ""
        return (
            f"banned <@{target}>{suffix}. "
            + (escape_mrkdwn(reason) or "no reason given.")
        )

    async def _tool_manage_scheduled_messages(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can schedule Slack messages")
        action = str(args.get("action") or "").strip().lower()
        if action not in {"schedule", "list", "cancel"}:
            return _error("action must be schedule, list, or cancel")
        client = ctx.bot_client or ctx.client
        if client is None:
            return _error("slack client not available")
        if action == "schedule":
            when_text = str(args.get("when") or "").strip()
            if not when_text:
                return _error("when is required")
            parsed = parse_when(when_text, tz=tzinfo(), require_rest=False)
            if parsed is None:
                return _error(
                    f"could not understand the time {when_text!r}; "
                    "try 'tomorrow 09:00' or 'in 2h'"
                )
            post_at = int(parsed.when.timestamp())
            now_ts = int(time.time())
            if post_at <= now_ts:
                return _error("that time is in the past")
            if post_at > now_ts + 120 * 86400:
                return _error("Slack only schedules messages up to 120 days ahead")
            text = str(args.get("text") or "").strip()
            if not text:
                return _error("text is required")
            if len(text) > 3900:
                return _error("message text is too long (max 3900 chars)")
            raw_channel = str(args.get("channel") or "here").strip()
            channel_id = await self._resolve_channel(ctx, raw_channel)
            if not channel_id:
                return _error(f"could not resolve channel {raw_channel!r}")
            formatted = disarm_broadcasts(format_mrkdwn(text))
            thread_ts = str(args.get("thread_ts") or "").strip() or None
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "post_at": post_at,
                "text": formatted,
                "unfurl_links": False,
                "unfurl_media": False,
            }
            if thread_ts:
                kwargs["thread_ts"] = thread_ts
            try:
                response = await client.chat_scheduleMessage(**kwargs)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error("the app needs `chat:write` to schedule messages")
                return _error(
                    f"could not schedule the message: {redact_error(code, 120)}"
                )
            data = response if isinstance(response, dict) else getattr(response, "data", None)
            data = data if isinstance(data, dict) else {}
            scheduled_id = data.get("scheduled_message_id") or ""
            human_when = format_when(parsed.when, tzinfo())
            return (
                f"scheduled message {scheduled_id!r} for <#{channel_id}> at {human_when}."
                if scheduled_id
                else f"scheduled message for <#{channel_id}> at {human_when}."
            )
        if action == "list":
            kwargs: dict[str, Any] = {"limit": 100}
            raw_channel = str(args.get("channel") or "").strip()
            if raw_channel:
                channel_id = await self._resolve_channel(ctx, raw_channel)
                if not channel_id:
                    return _error(f"could not resolve channel {raw_channel!r}")
                kwargs["channel"] = channel_id
            try:
                response = await client.chat_scheduledMessages_list(**kwargs)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error("the app needs `chat:write` to list scheduled messages")
                return _error(
                    f"could not list scheduled messages: {redact_error(code, 120)}"
                )
            data = response if isinstance(response, dict) else getattr(response, "data", None)
            data = data if isinstance(data, dict) else {}
            rows = data.get("scheduled_messages") or []
            payload = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                thread_ts_filter = str(args.get("thread_ts") or "").strip()
                if thread_ts_filter and str(row.get("thread_ts") or "") != thread_ts_filter:
                    continue
                payload.append(
                    {
                        "id": row.get("id"),
                        "channel_id": row.get("channel_id"),
                        "thread_ts": row.get("thread_ts") or "",
                        "post_at": row.get("post_at"),
                        "text": row.get("text") or "",
                    }
                )
            return _json(payload)
        scheduled_id = str(args.get("scheduled_id") or "").strip()
        if not scheduled_id:
            return _error("scheduled_id is required to cancel")
        raw_channel = str(args.get("channel") or "").strip()
        channel_id = ""
        if raw_channel:
            resolved = await self._resolve_channel(ctx, raw_channel)
            if not resolved:
                return _error(f"could not resolve channel {raw_channel!r}")
            channel_id = resolved
        else:
            try:
                response = await client.chat_scheduledMessages_list(limit=100)
                data = (
                    response
                    if isinstance(response, dict)
                    else getattr(response, "data", None)
                )
                for row in (data or {}).get("scheduled_messages") or []:
                    if isinstance(row, dict) and str(row.get("id") or "") == scheduled_id:
                        channel_id = str(row.get("channel_id") or "")
                        break
            except Exception:  # noqa: BLE001 - the delete call will report the real failure
                channel_id = ""
        if not channel_id:
            return _error(
                "i couldn't find that scheduled message; pass the channel too"
            )
        try:
            await client.chat_deleteScheduledMessage(
                channel=channel_id, scheduled_message_id=scheduled_id
            )
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
            if code == "missing_scope":
                return _error("the app needs `chat:write` to cancel scheduled messages")
            return _error(
                f"could not cancel the scheduled message: {redact_error(code, 120)}"
            )
        return f"cancelled scheduled message {scheduled_id!r} in <#{channel_id}>."

    async def _tool_manage_scheduled_tasks(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can manage scheduled AI tasks")
        action = str(args.get("action") or "list").strip().lower()
        if action not in {"list", "pause", "resume", "remove"}:
            return _error("action must be list, pause, resume, or remove")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        if action == "list":
            rows = db.scheduled_tasks(ctx.user_id)
            return _json(
                [
                    {
                        "id": row.get("id"),
                        "channel_id": row.get("channel_id"),
                        "thread_ts": row.get("thread_ts"),
                        "prompt": row.get("prompt") or "",
                        "recurrence": row.get("recurrence"),
                        "next_run": row.get("next_run"),
                        "enabled": bool(row.get("enabled")),
                        "last_result": row.get("last_result") or "",
                    }
                    for row in rows
                ]
            )
        try:
            task_id = int(args.get("task_id"))
        except (TypeError, ValueError):
            return _error(f"task_id is required to {action} a scheduled task")
        task = db.scheduled_task(task_id)
        if task is None or task.get("user_id") != ctx.user_id:
            return _error(f"no scheduled task `#{task_id}`")
        if action == "remove":
            db.delete_scheduled_task(task_id, ctx.user_id)
            return f"removed scheduled task `#{task_id}`."
        db.set_scheduled_task_enabled(task_id, action == "resume")
        return f"scheduled task `#{task_id}` is {'resumed' if action == 'resume' else 'paused'}."

    async def _tool_manage_anchors(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage anchors")
        from bot.db import iso, utcnow
        from bot.features import anchors as anchor_feature

        action = str(args.get("action") or "list").strip().lower()
        if action == "status":
            action = "list"
        if action not in {
            "list",
            "proposals",
            "propose",
            "approve",
            "deny",
            "on",
            "off",
            "repost",
            "remove",
        }:
            return _error(
                "action must be list, proposals, propose, approve, deny, on, off, repost, or remove"
            )
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        client = ctx.bot_client or ctx.client
        if action == "proposals":
            required = anchor_feature._required(db)
            return _json(
                [
                    {
                        "id": row.get("id"),
                        "channel_id": row.get("channel_id"),
                        "text": row.get("text") or "",
                        "proposed_by": row.get("proposed_by") or "",
                        "approvals": db.anchor_approval_count(int(row["id"])),
                        "required": required,
                        "created_at": row.get("created_at"),
                        "expires_at": row.get("expires_at"),
                        "expired": anchor_feature._expired(row),
                    }
                    for row in db.pending_anchor_proposals()
                ]
            )
        if action == "list":
            rows = db.anchors()
            payload = []
            for anchor in rows:
                pending = db.pending_anchor_proposal(str(anchor["channel_id"]))
                item: dict[str, Any] = {
                    "channel_id": anchor["channel_id"],
                    "enabled": bool(anchor.get("enabled")),
                    "text": anchor.get("text") or "",
                    "message_ts": anchor.get("message_ts") or "",
                }
                if pending:
                    item["pending_proposal"] = {
                        "id": pending["id"],
                        "approvals": db.anchor_approval_count(int(pending["id"])),
                        "required": anchor_feature._required(db),
                    }
                payload.append(item)
            return _json(payload)
        if action == "propose":
            raw_channel = str(args.get("channel") or "here").strip()
            target = await self._resolve_channel(ctx, raw_channel)
            if not target:
                return _error(f"could not resolve channel {raw_channel!r}")
            body = str(args.get("text") or "").strip()
            if not body:
                return _error("anchor text is required")
            if len(body) > anchor_feature.MAX_ANCHOR_CHARS:
                return _error(
                    f"that anchor is longer than {anchor_feature.MAX_ANCHOR_CHARS} chars"
                )
            existing = db.pending_anchor_proposal(target)
            if existing:
                return _error(
                    f"<#{target}> already has pending proposal #{existing['id']}"
                )
            expires_at = iso(
                utcnow() + timedelta(days=anchor_feature._expiry_days(db))
            )
            proposal_id = db.create_anchor_proposal(target, body, ctx.user_id, expires_at)
            db.approve_anchor_proposal(proposal_id, ctx.user_id)
            proposal = db.anchor_proposal(proposal_id) or {}
            if anchor_feature._required(db) <= 1:
                ok, message = await anchor_feature._apply_if_ready(
                    client, proposal, applied_by=ctx.user_id
                )
                return message if ok else _error(message)
            await anchor_feature._post_review(client, proposal, ctx.channel_id or target)
            return (
                f"proposal #{proposal_id} created for <#{target}>. it needs "
                f"{anchor_feature._required(db)} approvals; yours counts."
            )
        if action in {"approve", "deny"}:
            try:
                proposal_id = int(args.get("proposal_id"))
            except (TypeError, ValueError):
                return _error(f"proposal_id is required to {action} an anchor proposal")
            if action == "deny":
                ok, message = await anchor_feature.deny_proposal(
                    client, proposal_id, ctx.user_id
                )
                return message if ok else _error(message)
            ok, message = await anchor_feature.approve_proposal(
                client, proposal_id, ctx.user_id
            )
            return message if ok else _error(message)
        raw_channel = str(args.get("channel") or "here").strip()
        target = await self._resolve_channel(ctx, raw_channel)
        if not target:
            return _error(f"could not resolve channel {raw_channel!r}")
        anchor = db.anchor(target)
        if action == "remove":
            if anchor is None:
                return _error(f"<#{target}> has no anchor.")
            cleanup_ok, cleanup_msg = await anchor_feature._remove_message(client, anchor)
            if not cleanup_ok:
                return _error(
                    f"could not remove the anchor message: {cleanup_msg}; the stored anchor was kept"
                )
            removed = db.delete_anchor(target)
            if not removed:
                return _error(f"<#{target}> has no anchor.")
            note = (
                " (message was already gone)"
                if cleanup_msg == "already_missing"
                else ""
            )
            return f"anchor removed from <#{target}>{note}."
        if anchor is None:
            return _error(f"<#{target}> has no anchor.")
        if action == "off":
            db.set_anchor_enabled(target, False)
            cleanup_ok, cleanup_msg = await anchor_feature._remove_message(client, anchor)
            if not cleanup_ok:
                return _error(
                    f"anchor off in <#{target}> (future reposts stopped), but the "
                    f"existing message could not be removed: {cleanup_msg}; the stored "
                    "anchor was kept for cleanup"
                )
            note = (
                " (message was already gone)"
                if cleanup_msg == "already_missing"
                else ""
            )
            return f"anchor off in <#{target}>{note}."
        ok, message = await anchor_feature._apply(
            client, {**anchor, "channel_id": target}, applied_by=ctx.user_id
        )
        return message if ok else _error(message)

    async def _tool_manage_help_channels(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can configure help channels")
        action = str(args.get("action") or "list").strip().lower()
        if action not in {"list", "add", "remove"}:
            return _error("action must be list, add, or remove")
        if action == "list":
            return _json(
                [
                    {
                        "channel_id": row.get("channel_id"),
                        "mode": row.get("mode") or "ask",
                        "created_by": row.get("created_by") or "",
                    }
                    for row in ctx.db.list_help_channels()
                ]
            )
        raw_channel = str(args.get("channel") or "here").strip()
        channel_id = await self._resolve_channel(ctx, raw_channel)
        if not channel_id:
            return _error(f"could not resolve channel {raw_channel!r}")
        if action == "add":
            mode = str(args.get("mode") or "ask").strip().lower()
            if mode not in {"ask", "suggest"}:
                return _error("mode must be ask or suggest")
            ctx.db.add_help_channel(channel_id, mode=mode, created_by=ctx.user_id)
            return f"help first-pass enabled in <#{channel_id}> (`{mode}`)."
        removed = ctx.db.remove_help_channel(channel_id)
        if removed:
            return f"removed <#{channel_id}> from help channels."
        return _error(f"<#{channel_id}> was not configured as a help channel.")

    async def _tool_manage_faq(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage the FAQ")
        action = str(args.get("action") or "list").strip().lower()
        if action not in {
            "list",
            "search",
            "add",
            "update",
            "remove",
            "clear",
            "import_canvas",
        }:
            return _error(
                "action must be list, search, add, update, remove, clear, or import_canvas"
            )
        if action == "import_canvas":
            canvas_id = str(args.get("canvas_id") or "").strip()
            if not canvas_id:
                return _error("canvas_id is required to import FAQ entries")
            from bot.slack_canvas import CanvasError, parse_faq_html, read_canvas

            try:
                data = await read_canvas(
                    ctx.bot_client or ctx.client,
                    canvas_id,
                    token=self._canvas_token(ctx),
                )
            except CanvasError as exc:
                return _error(str(exc))
            entries = parse_faq_html(str(data.get("html") or ""))
            if not entries:
                return _error(
                    "i read the canvas but found no question/answer pairs"
                )
            try:
                imported = ctx.db.replace_faq(entries, created_by=ctx.user_id)
            except ValueError as exc:
                return _error(f"canvas import rejected; nothing was changed: {exc}")
            return f"imported {imported} FAQ entries from `{inline_code(canvas_id)}`."
        query = str(args.get("query") or "").strip()
        if action in {"list", "search"}:
            if query:
                rows = ctx.db.search_faq(query, limit=50)
            else:
                rows = ctx.db.list_faq(100)
            return _json(
                [
                    {
                        "id": row.get("id"),
                        "question": row.get("question"),
                        "answer": row.get("answer"),
                        "section_id": row.get("section_id") or "",
                    }
                    for row in rows
                ]
            )
        if action == "add":
            question = str(args.get("question") or "").strip()
            answer = str(args.get("answer") or "").strip()
            if not question or not answer:
                return _error("question and answer are required to add an FAQ entry")
            faq_id = ctx.db.add_faq(question, answer, created_by=ctx.user_id)
            return f"added FAQ entry `#{faq_id}`."
        if action == "update":
            raw_id = args.get("entry_id")
            try:
                faq_id = int(raw_id)
            except (TypeError, ValueError):
                return _error("entry_id is required to update an FAQ entry")
            question = str(args.get("question") or "").strip()
            answer = str(args.get("answer") or "").strip()
            if not question and not answer:
                return _error("provide a new question or answer to update")
            if not ctx.db.update_faq(faq_id, question=question, answer=answer):
                return _error(f"no FAQ entry `#{faq_id}`")
            return f"updated FAQ entry `#{faq_id}`."
        if action == "remove":
            try:
                faq_id = int(args.get("entry_id"))
            except (TypeError, ValueError):
                return _error("entry_id is required to remove an FAQ entry")
            if not ctx.db.delete_faq(faq_id):
                return _error(f"no FAQ entry `#{faq_id}`")
            return f"removed FAQ entry `#{faq_id}`."
        count = ctx.db.clear_faq()
        return f"removed {count} FAQ entries."

    async def _tool_manage_snippet(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage snippets")
        from bot.features.snippets import MAX_BODY, normalize_name

        action = str(args.get("action") or "list").strip().lower()
        if action not in {"list", "add", "remove"}:
            return _error("action must be list, add, or remove")
        if action == "list":
            rows = ctx.db.list_snippets(200)
            query = str(args.get("query") or "").strip().lower()
            if query:
                rows = [
                    row
                    for row in rows
                    if query in str(row.get("name") or "").lower()
                    or query in str(row.get("body") or "").lower()
                ]
            return _json(
                [
                    {
                        "name": row.get("name"),
                        "body": row.get("body"),
                        "uses": row.get("uses", 0),
                        "updated_at": row.get("updated_at") or row.get("created_at"),
                    }
                    for row in rows
                ]
            )
        raw_name = str(args.get("name") or "").strip()
        name = normalize_name(raw_name)
        if not name:
            return _error(
                "snippet name must be letters, numbers, - or _ (max 40), no leading ?"
            )
        if action == "remove":
            if ctx.db.delete_snippet(name):
                return f"removed snippet `?{name}`."
            return _error(f"no snippet named `?{name}`")
        body = str(args.get("body") or "").strip()
        if not body:
            return _error("body is required to add a snippet")
        if len(body) > MAX_BODY:
            return _error(f"snippet body is too long (max {MAX_BODY} chars)")
        existing = ctx.db.snippet(name)
        ctx.db.add_snippet(name, body, created_by=ctx.user_id)
        verb = "updated" if existing else "added"
        return f"{verb} snippet `?{name}` (trigger it with `?{name}` in a thread)."

    async def _list_bookmarks(
        self, client, channel_id: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        try:
            response = await client.bookmarks_list(channel_id=channel_id)
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
            if code == "missing_scope":
                return None, (
                    "the app is missing the `bookmarks:read` scope; reinstall it "
                    "from the manifest and try again"
                )
            if code in {"channel_not_found", "not_in_channel", "missing_channel"}:
                return None, "i can't access that channel's bookmarks"
            return None, f"could not list bookmarks: {redact_error(code, 120)}"
        raw = response.get("bookmarks") if hasattr(response, "get") else None
        return (
            [item for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else [],
            None,
        )

    async def _tool_manage_bookmarks(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage bookmarks")
        action = str(args.get("action") or "list").strip().lower()
        if action not in {"list", "add", "edit", "remove"}:
            return _error("action must be list, add, edit, or remove")
        raw_channel = str(args.get("channel") or "here").strip()
        channel_id = await self._resolve_channel(ctx, raw_channel)
        if not channel_id:
            return _error(f"could not resolve channel {raw_channel!r}")
        client = ctx.bot_client or ctx.client
        if client is None:
            return _error("slack client not available")
        if action == "list":
            bookmarks, list_error = await self._list_bookmarks(client, channel_id)
            if list_error:
                return _error(list_error)
            return _json(
                [
                    {
                        "id": item.get("id"),
                        "title": item.get("title"),
                        "link": item.get("link"),
                        "type": item.get("type"),
                        "emoji": item.get("emoji") or "",
                    }
                    for item in (bookmarks or [])
                ]
            )
        if action == "add":
            title = str(args.get("title") or "").strip()
            link = str(args.get("link") or "").strip()
            if not title:
                return _error("title is required")
            if len(title) > 100:
                return _error("bookmark title is too long (max 100)")
            if not link:
                return _error("link is required")
            if len(link) > 2000:
                return _error("bookmark link is too long (max 2000)")
            url_error = check_http_url(link)
            if url_error:
                return _error(f"invalid bookmark link: {url_error}")
            kwargs: dict[str, Any] = {
                "channel_id": channel_id,
                "title": title,
                "type": "link",
                "link": link,
            }
            emoji = str(args.get("emoji") or "").strip()
            if emoji:
                emoji = emoji.strip(":")
                if emoji:
                    kwargs["emoji"] = f":{emoji}:"
            try:
                response = await client.bookmarks_add(**kwargs)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the app is missing the `bookmarks:write` scope; reinstall "
                        "it from the manifest and try again"
                    )
                return _error(
                    f"could not add the bookmark: {redact_error(code, 120)}"
                )
            created = (
                response.get("bookmark") if hasattr(response, "get") else None
            )
            created = created if isinstance(created, dict) else {}
            suffix = f" (id {created.get('id')})" if created.get("id") else ""
            return (
                f"added bookmark {escape_mrkdwn(title)!r} to <#{channel_id}>{suffix}."
            )
        raw_bookmark = str(args.get("bookmark_id") or "").strip()
        if not raw_bookmark:
            return _error("bookmark_id (or exact title) is required")
        bookmark_id = raw_bookmark
        bookmarks, list_error = await self._list_bookmarks(client, channel_id)
        if list_error:
            return _error(list_error)
        exact_id = next(
            (
                item
                for item in bookmarks or []
                if str(item.get("id") or "") == raw_bookmark
            ),
            None,
        )
        if exact_id is not None:
            bookmark_id = str(exact_id.get("id") or raw_bookmark)
        else:
            title_matches = [
                item
                for item in bookmarks or []
                if str(item.get("title") or "").strip().lower()
                == raw_bookmark.lower()
            ]
            if len(title_matches) > 1:
                return _error(
                    f"multiple bookmarks are titled {raw_bookmark!r}; pass the bookmark id"
                )
            if len(title_matches) == 1:
                bookmark_id = str(title_matches[0].get("id") or raw_bookmark)
        if action == "edit":
            fields: dict[str, Any] = {}
            title = str(args.get("title") or "").strip()
            if title:
                if len(title) > 100:
                    return _error("bookmark title is too long (max 100)")
                fields["title"] = title
            link = str(args.get("link") or "").strip()
            if link:
                if len(link) > 2000:
                    return _error("bookmark link is too long (max 2000)")
                url_error = check_http_url(link)
                if url_error:
                    return _error(f"invalid bookmark link: {url_error}")
                fields["link"] = link
            emoji = str(args.get("emoji") or "").strip()
            if emoji:
                emoji = emoji.strip(":")
                if emoji:
                    fields["emoji"] = f":{emoji}:"
            if not fields:
                return _error("provide title, link, or emoji to edit")
            try:
                await client.bookmarks_edit(
                    channel_id=channel_id, bookmark_id=bookmark_id, **fields
                )
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the app is missing the `bookmarks:write` scope; reinstall "
                        "it from the manifest and try again"
                    )
                if code in {"bookmark_not_found", "not_found"}:
                    return _error(
                        f"no bookmark matching {raw_bookmark!r} in <#{channel_id}>"
                    )
                return _error(
                    f"could not edit the bookmark: {redact_error(code, 120)}"
                )
            return f"updated bookmark {escape_mrkdwn(raw_bookmark)!r} in <#{channel_id}>."
        try:
            await client.bookmarks_remove(
                channel_id=channel_id, bookmark_id=bookmark_id
            )
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
            if code == "missing_scope":
                return _error(
                    "the app is missing the `bookmarks:write` scope; reinstall it "
                    "from the manifest and try again"
                )
            if code in {"bookmark_not_found", "not_found"}:
                return _error(f"no bookmark matching {raw_bookmark!r} in <#{channel_id}>")
            return _error(
                f"could not remove the bookmark: {redact_error(code, 120)}"
            )
        return f"removed bookmark {escape_mrkdwn(raw_bookmark)!r} from <#{channel_id}>."

    async def _tool_spawn_invite_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn invite buttons")
        raw_target = str(args.get("target_channel") or "").strip()
        if not raw_target:
            return _error("target_channel is required")
        target_id = await self._resolve_channel(ctx, raw_target)
        if not target_id:
            return _error(f"could not resolve target channel {raw_target!r}")
        if target_id.startswith("D"):
            return _error("target_channel must be a channel, not a DM")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        info = await channel_info(
            ctx.user_client or ctx.bot_client or ctx.client, target_id
        )
        if not info:
            info = await channel_info(ctx.bot_client or ctx.client, target_id)
        target_name = str((info or {}).get("name") or "").strip()
        label = str(args.get("label") or "").strip()
        if not label:
            label = f"join #{target_name}" if target_name else "join channel"
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        raw_text = str(args.get("text") or "").strip()
        blocks: list[dict[str, Any]] = []
        if raw_text:
            formatted = disarm_broadcasts(format_mrkdwn(raw_text))
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
            )
            fallback = formatted
        else:
            fallback = escape_mrkdwn(label)
        blocks.extend(spawn.invite_button_blocks(label, target_id))
        result = await self._post_spawn_message(
            ctx, channel_id, fallback, blocks, thread_ts=thread_ts
        )
        if not result:
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned an invite button for <#{target_id}> in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_spawn_access_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn access buttons")
        from bot.features import access

        if not access.access_enabled():
            return _error(
                "tier 2 access isn't set up yet; configure an access channel first "
                "(/nugget setup channels or ACCESS_CHANNEL_ID)."
            )
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        raw_text = str(args.get("text") or "").strip()
        intro = (
            disarm_broadcasts(format_mrkdwn(raw_text)) if raw_text else None
        )
        blocks = access.panel_blocks(intro)
        fallback = intro or "tier 2 access: hit the button to request it"
        result = await self._post_spawn_message(
            ctx, channel_id, fallback, blocks, thread_ts=thread_ts
        )
        if not result:
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned an access-request button in {loc} (ts {result.get('ts')})."

    async def _tool_spawn_info_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn buttons")
        label = str(args.get("label") or "").strip()
        body = str(args.get("body") or "").strip()
        if not label:
            return _error("label is required")
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        if not body:
            return _error("body text is required")
        if len(body) > 4000:
            return _error("body text is too long (max 4000)")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        info_id = spawn.create_info_button(
            db,
            body=body,
            created_by=ctx.user_id,
        )
        raw_text = str(args.get("text") or "").strip()
        blocks: list[dict[str, Any]] = []
        if raw_text:
            formatted = disarm_broadcasts(format_mrkdwn(raw_text))
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
            )
            fallback = formatted
        else:
            fallback = escape_mrkdwn(label)
        blocks.extend(spawn.info_button_blocks(info_id, label))
        result = await self._post_spawn_message(
            ctx, channel_id, fallback, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_info_button(info_id)
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned an info button {escape_mrkdwn(label)!r} in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_spawn_link_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn buttons")
        url = str(args.get("url") or "").strip()
        label = str(args.get("label") or "").strip()
        if not url:
            return _error("url is required")
        if len(url) > 2000:
            return _error("that url is too long")
        url_error = check_http_url(url, https_only=True)
        if url_error:
            return _error(f"invalid button url: {url_error}")
        if not label:
            return _error("label is required")
        if len(label) > 75:
            return _error("button label must be 75 characters or fewer")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        raw_text = str(args.get("text") or "").strip()
        blocks: list[dict[str, Any]] = []
        if raw_text:
            formatted = disarm_broadcasts(format_mrkdwn(raw_text))
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
            )
            fallback = formatted
        else:
            fallback = escape_mrkdwn(label)
        blocks.extend(spawn.link_button_blocks(label, url))
        result = await self._post_spawn_message(
            ctx, channel_id, fallback, blocks, thread_ts=thread_ts
        )
        if not result:
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned a link button {escape_mrkdwn(label)!r} -> {escape_mrkdwn(url)} "
            f"in {loc} (ts {result.get('ts')})."
        )

    async def _tool_spawn_checkin(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn check-ins")
        title = str(args.get("title") or "").strip()
        if not title:
            return _error("title is required")
        description = str(args.get("description") or "").strip()
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        db = runtime.db or ctx.db
        if db is None:
            return _error("the database isn't ready")
        checkin_id = spawn.create_checkin(
            db,
            channel_id=channel_id,
            title=title,
            description=description,
            created_by=ctx.user_id,
        )
        payload = spawn.checkin_message(db, checkin_id)
        if payload is None:
            db.delete_checkin(checkin_id)
            return _error("could not create the check-in")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            db.delete_checkin(checkin_id)
            return _error(
                "slack rejected the check-in. make sure the bot is in that channel."
            )
        db.set_checkin_message(checkin_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned check-in `#{checkin_id}` in {loc} (ts {result.get('ts')})."

    async def _tool_manage_usergroups(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can manage ping groups")
        action = str(args.get("action") or "list").strip().lower()
        if action not in {
            "list",
            "members",
            "create",
            "update",
            "enable",
            "add_member",
            "remove_member",
            "delete",
        }:
            return _error(f"unknown action: {action}")
        group_client = ctx.user_client or runtime.user_client
        if group_client is None:
            return _error(
                "managing ping groups needs a user token with "
                "`usergroups:read` and `usergroups:write`"
            )
        if action == "list":
            groups = await all_usergroups(group_client)
            if groups is None:
                return _error(
                    "couldn't list ping groups: the user token needs `usergroups:read`"
                )
            return _json(
                [
                    {
                        "id": group.get("id"),
                        "handle": group.get("handle"),
                        "name": group.get("name"),
                        "description": group.get("description") or "",
                        "users_count": group.get("users_count"),
                    }
                    for group in groups
                ]
            )
        if action == "create":
            name = str(args.get("name") or "").strip()
            if not name:
                return _error("name is required to create a ping group")
            handle = str(args.get("handle") or "").strip().lstrip("@").strip()
            if handle and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", handle.lower()):
                return _error(
                    "handle can only use lowercase letters, numbers, - and _"
                )
            kwargs: dict[str, Any] = {"name": name[:100]}
            if handle:
                kwargs["handle"] = handle.lower()
            description = str(args.get("description") or "").strip()
            if description:
                kwargs["description"] = description[:500]
            try:
                response = await group_client.usergroups_create(**kwargs)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the user token is missing the `usergroups:write` scope"
                    )
                return _error(
                    f"could not create the ping group: {redact_error(code, 120)}"
                )
            created = response.get("usergroup") if hasattr(response, "get") else None
            created = created if isinstance(created, dict) else {}
            label = spawn.group_label(created) if created else f"@{handle or name}"
            return (
                f"created ping group {escape_mrkdwn(label)}"
                + (f" (`{inline_code(str(created.get('id')))}`)" if created.get("id") else "")
                + "."
            )
        raw_group = str(args.get("group") or "").strip()
        if not raw_group:
            return _error("group is required")
        group, group_error = await spawn.resolve_ping_group(
            group_client, raw_group, include_disabled=action == "enable"
        )
        if group is None:
            return _error(group_error or "could not resolve ping group")
        group_id = str(group.get("id") or "").strip()
        label = spawn.group_label(group)
        if action == "members":
            members = await usergroup_members(group_client, group_id)
            if members is None:
                return _error(
                    "couldn't list members: the user token needs `usergroups:read`"
                )
            return _json(
                {
                    "group": label,
                    "id": group_id,
                    "count": len(members),
                    "members": members,
                }
            )
        if action == "update":
            fields: dict[str, Any] = {}
            for key, limit in (("name", 100), ("description", 500)):
                value = str(args.get(key) or "").strip()
                if value:
                    fields[key] = value[:limit]
            handle = str(args.get("handle") or "").strip().lstrip("@").strip()
            if handle:
                if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", handle.lower()):
                    return _error(
                        "handle can only use lowercase letters, numbers, - and _"
                    )
                fields["handle"] = handle.lower()
            if not fields:
                return _error("provide name, handle, or description to update")
            try:
                await group_client.usergroups_update(usergroup=group_id, **fields)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the user token is missing the `usergroups:write` scope"
                    )
                return _error(
                    f"could not update the ping group: {redact_error(code, 120)}"
                )
            return f"updated ping group {escape_mrkdwn(label)}."
        if action == "enable":
            try:
                await group_client.usergroups_enable(usergroup=group_id)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the user token is missing the `usergroups:write` scope"
                    )
                return _error(
                    f"could not enable the ping group: {redact_error(code, 120)}"
                )
            return f"enabled ping group {escape_mrkdwn(label)}."
        if action in {"add_member", "remove_member"}:
            query = str(args.get("user") or "").strip()
            if not query:
                return _error("user is required")
            user = await self._find_user(ctx, query)
            if not user or not user.get("id"):
                return _error(f"could not find a user matching {query!r}")
            target_id = str(user.get("id"))
            if action == "add_member":
                result = await ensure_usergroup_member(
                    group_client, group_id, target_id
                )
                if result == "added":
                    return f"added <@{target_id}> to {escape_mrkdwn(label)}."
                if result == "already":
                    return f"<@{target_id}> is already in {escape_mrkdwn(label)}."
                return _error(
                    "couldn't add them: the user token may be missing `usergroups:write`"
                )
            result = await ensure_usergroup_not_member(
                group_client, group_id, target_id
            )
            if result == "removed":
                return f"removed <@{target_id}> from {escape_mrkdwn(label)}."
            if result == "not_member":
                return f"<@{target_id}> wasn't in {escape_mrkdwn(label)}."
            return _error(
                "couldn't remove them: the token may be missing `usergroups:write`, "
                "or Slack refused to leave the ping group empty"
            )
        if action == "delete":
            try:
                await group_client.usergroups_disable(usergroup=group_id)
            except Exception as exc:  # noqa: BLE001
                code = error_code(exc)
                if code == "missing_scope":
                    return _error(
                        "the user token is missing the `usergroups:write` scope"
                    )
                return _error(
                    f"could not delete the ping group: {redact_error(code, 120)}"
                )
            return f"deleted ping group {escape_mrkdwn(label)}."

    async def _tool_spawn_role_picker(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn role pickers")
        raw_groups = args.get("groups")
        if isinstance(raw_groups, str):
            raw_groups = [
                item.strip()
                for item in re.split(r"[,\n]+", raw_groups)
                if item.strip()
            ]
        if not isinstance(raw_groups, list) or not raw_groups:
            return _error("groups is required")
        if len(raw_groups) > 10:
            return _error("a role picker can have at most 10 groups")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        group_client = ctx.user_client or runtime.user_client
        if group_client is None:
            return _error(
                "managing ping groups needs a user token with "
                "`usergroups:read` and `usergroups:write`"
            )
        default_id = None
        if runtime.db is not None:
            default_id = runtime.db.kv_get("config:usergroup_id")
        if not default_id:
            default_id = getattr(ctx.settings, "usergroup_id", None)
        if not isinstance(default_id, str) or not default_id.strip():
            default_id = None
        resolved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_groups:
            group, group_error = await spawn.resolve_ping_group(
                group_client, str(raw).strip(), default_id=default_id
            )
            if group is None:
                return _error(group_error or f"could not resolve ping group {raw!r}")
            group_id = str(group.get("id") or "").strip()
            if not group_id or group_id in seen:
                continue
            seen.add(group_id)
            resolved.append(group)
        if not resolved:
            return _error("no ping groups matched")
        raw_text = str(args.get("text") or "").strip() or (
            "*pick your ping groups*\npress a role below to join or leave it."
        )
        formatted = disarm_broadcasts(format_mrkdwn(raw_text))
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
        ] + spawn.role_picker_blocks(resolved)
        result = await self._post_spawn_message(
            ctx, channel_id, formatted, blocks, thread_ts=thread_ts
        )
        if not result:
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        labels = ", ".join(spawn.group_label(group) for group in resolved)
        return (
            f"spawned a role picker for {escape_mrkdwn(labels)} in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_spawn_poll(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn polls")
        from bot.features import polls

        question = str(args.get("question") or "").strip()
        raw_options = args.get("options")
        if isinstance(raw_options, str):
            raw_options = [item for item in re.split(r"[|\n]+", raw_options) if item.strip()]
        options: list[str] = []
        if isinstance(raw_options, list):
            for item in raw_options:
                text = str(item).strip()
                if text:
                    options.append(text)
        if not question:
            return _error("question is required")
        if len(options) < 2:
            return _error("a poll needs at least 2 options")
        if len(options) > 10:
            return _error("a poll can have at most 10 options")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        if runtime.db is None:
            return _error("the database isn't ready")
        poll_id = polls.new_poll(
            # only a literal true makes the poll public; "false" stays private
            question, options, ctx.user_id, anonymous=args.get("public") is not True
        )
        payload = polls.poll_message(poll_id)
        if payload is None:
            return _error("could not create the poll")
        text, blocks = payload
        result = await self._post_spawn_message(
            ctx, channel_id, text, blocks, thread_ts=thread_ts
        )
        if not result:
            runtime.db.close_poll(poll_id)
            return _error(
                "slack rejected the poll. make sure the bot is in that channel."
            )
        polls.bind_poll_channel(poll_id, channel_id, str(result.get("ts") or ""))
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return f"spawned poll `#{poll_id}` in {loc} (ts {result.get('ts')})."

    async def _tool_spawn_group_button(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can spawn buttons")
        mode = str(args.get("mode") or "join").strip().lower()
        if mode not in {"join", "leave", "panel"}:
            return _error("mode must be join, leave, or panel")
        channel_id, thread_ts, target_error = await self._spawn_target(args, ctx)
        if target_error or not channel_id:
            return _error(target_error or "could not resolve channel")
        group_client = ctx.user_client or runtime.user_client
        if group_client is None:
            return _error(
                "managing ping groups needs a user token with "
                "`usergroups:read` and `usergroups:write`"
            )
        default_id = None
        if runtime.db is not None:
            default_id = runtime.db.kv_get("config:usergroup_id")
        if not default_id:
            default_id = getattr(ctx.settings, "usergroup_id", None)
        if not isinstance(default_id, str) or not default_id.strip():
            default_id = None
        group, group_error = await spawn.resolve_ping_group(
            group_client,
            str(args.get("group") or "").strip(),
            default_id=default_id,
        )
        if group is None:
            return _error(group_error or "could not resolve ping group")
        group_id = str(group.get("id") or "").strip()
        if not group_id:
            return _error("that ping group has no id")
        label = spawn.group_label(group)
        if mode == "panel":
            action_text = "join or leave the ping group"
        elif mode == "leave":
            action_text = "leave the ping group"
        else:
            action_text = "join the ping group"
        raw_text = str(args.get("text") or "").strip()
        display_text = raw_text or (
            f"*{escape_mrkdwn(label)}* :bell:\npress below to {action_text}."
        )
        formatted = disarm_broadcasts(format_mrkdwn(display_text))
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": formatted[:2900]}}
        ] + spawn.group_button_blocks(group_id, mode=mode, label=label)
        result = await self._post_spawn_message(
            ctx, channel_id, formatted, blocks, thread_ts=thread_ts
        )
        if not result:
            return _error(
                "slack rejected the message. make sure the bot is in that channel."
            )
        loc = (
            f"<#{channel_id}> (thread {thread_ts})"
            if thread_ts
            else f"<#{channel_id}>"
        )
        return (
            f"spawned a {mode} button for {escape_mrkdwn(label)} in {loc} "
            f"(ts {result.get('ts')})."
        )

    async def _tool_post_message(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can post messages")
        channel_value = str(args.get("channel") or "here").strip()
        text = str(args.get("text") or "").strip()
        as_user = bool(args.get("as_user", False))
        signature = args.get("signature") is not False
        if not text:
            return _error("message text is required")
        channel_id = await self._resolve_channel(ctx, channel_value)
        if not channel_id:
            return _error(f"could not resolve channel {channel_value!r}")
        route = await self._post_route(ctx, as_user)
        if route.error or not route.client:
            return _error(route.error or "slack client not available")
        thread_ts = str(args.get("thread_ts") or "").strip() or None
        formatted = disarm_broadcasts(format_mrkdwn(text))
        blocks = None
        if as_user and signature:
            signature_text = _posted_by_signature(ctx)
            if "sent by <@" not in formatted.lower():
                blocks = _owner_message_blocks(formatted, signature_text)
                formatted = f"{formatted}\n\n{signature_text}"
        post_kwargs = dict(route.customize or {})
        if not as_user and not post_kwargs:
            post_kwargs.update(await boi_customization(route.client))
        result = await post(
            route.client,
            channel_id,
            formatted,
            blocks=blocks,
            thread_ts=thread_ts,
            **post_kwargs,
        )
        if (
            not result
            and not as_user
            and ctx.user_client is not None
            and ctx.user_client is not route.client
        ):
            # The bot app may not be in a channel Boi is in. Fall back to the
            # user account so the message still lands as Boi.
            result = await post(
                ctx.user_client,
                channel_id,
                formatted,
                blocks=blocks,
                thread_ts=thread_ts,
            )
        if not result:
            if route.customize:
                return _error(
                    "slack rejected the message. if this is the first time, the app needs "
                    "the `chat:write.customize` scope and a reinstall."
                )
            return _error("slack rejected the message")
        loc = f"<#{channel_id}> (thread {thread_ts})" if thread_ts else f"<#{channel_id}>"
        return f"posted to {loc} (ts {result.get('ts')}) as {_sender_label(route)}."

    async def _tool_slack_status(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("manage Slack status")
        if ctx.user_client is None:
            return _error("user client is not configured (needs SLACK_USER_TOKEN)")
        action = str(args.get("action") or "get").lower().strip()
        if action == "get":
            try:
                resp = await ctx.user_client.users_profile_get()
                profile = resp.get("profile") or {}
                return _json(
                    {
                        "status_text": profile.get("status_text") or "",
                        "status_emoji": profile.get("status_emoji") or "",
                        "status_expiration": profile.get("status_expiration") or 0,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to get status: {redact_error(str(exc), 160)}")
        if action == "set":
            text = str(args.get("text") or "").strip()
            emoji = str(args.get("emoji") or "").strip()
            if emoji and not (emoji.startswith(":") and emoji.endswith(":")):
                emoji = f":{emoji.strip(':')}:"
            exp = 0
            minutes = args.get("minutes")
            if minutes is not None:
                try:
                    mins = int(minutes)
                    if mins > 0:
                        exp = int(time.time()) + mins * 60
                except (TypeError, ValueError):
                    pass
            profile = {
                "status_text": text[:100],
                "status_emoji": emoji,
                "status_expiration": exp,
            }
            try:
                await ctx.user_client.users_profile_set(profile=profile)
                return f"updated Slack status: {emoji} {text}".strip()
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to set status: {redact_error(str(exc), 160)}")
        if action == "clear":
            try:
                await ctx.user_client.users_profile_set(
                    profile={"status_text": "", "status_emoji": "", "status_expiration": 0}
                )
                return "cleared Slack status."
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to clear status: {redact_error(str(exc), 160)}")
        return _error(f"unknown slack_status action: {action}")

    async def _tool_slack_dnd(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("manage DND")
        if ctx.user_client is None:
            return _error("user client is not configured (needs SLACK_USER_TOKEN)")
        action = str(args.get("action") or "info").lower().strip()
        if action == "info":
            try:
                resp = await ctx.user_client.dnd_info()
                return _json(
                    {
                        "dnd_enabled": resp.get("dnd_enabled"),
                        "snooze_enabled": resp.get("snooze_enabled"),
                        "snooze_endtime": resp.get("snooze_endtime"),
                        "snooze_remaining": resp.get("snooze_remaining"),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to get dnd info: {redact_error(str(exc), 160)}")
        if action == "snooze":
            try:
                minutes = _int_arg(args, "minutes", 0, 0, 10080)
            except (TypeError, ValueError):
                minutes = 0
            if minutes <= 0:
                return _error("minutes must be a positive integer")
            try:
                await ctx.user_client.dnd_setSnooze(num_minutes=minutes)
                return f"snoozed notifications for {minutes} minute(s)."
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to set snooze: {redact_error(str(exc), 160)}")
        if action == "end":
            try:
                await ctx.user_client.dnd_endSnooze()
                return "ended DND snooze."
            except Exception as exc:  # noqa: BLE001
                return _error(f"failed to end snooze: {redact_error(str(exc), 160)}")
        return _error(f"unknown slack_dnd action: {action}")

    async def _tool_slack_react(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("react to messages")
        action = str(args.get("action") or "add").lower().strip()
        channel_val = str(args.get("channel") or "").strip()
        ts = str(args.get("timestamp") or "").strip()
        if channel_val and not ts:
            ref_cid, ref_ts = parse_slack_ref(channel_val)
            if ref_cid and ref_ts:
                channel_val, ts = ref_cid, ref_ts
        emoji = str(args.get("emoji") or "").strip().strip(":")
        as_user = bool(args.get("as_user", False))
        if as_user and not ctx.is_owner:
            return _error("only the owner can react as the user account (as_user=true)")
        if not emoji:
            return _error("emoji name is required")
        if not ts:
            return _error("timestamp is required")
        channel_id = await self._resolve_channel(ctx, channel_val)
        if not channel_id:
            return _error(f"could not resolve channel {channel_val!r}")
        if as_user:
            if ctx.user_client is None:
                return _error("SLACK_USER_TOKEN is not configured, so Boi cannot react")
            target_client = ctx.user_client
        else:
            target_client = ctx.bot_client or ctx.client
        sender = "Boi" if as_user else "Bot app"
        try:
            if action == "add":
                await target_client.reactions_add(channel=channel_id, timestamp=ts, name=emoji)
                return f"added :{emoji}: to {ts} in <#{channel_id}> as {sender}."
            if action == "remove":
                await target_client.reactions_remove(channel=channel_id, timestamp=ts, name=emoji)
                return f"removed :{emoji}: from {ts} in <#{channel_id}> as {sender}."
            return _error(f"unknown reaction action: {action}")
        except Exception as exc:  # noqa: BLE001
            return _error(f"slack reaction failed: {error_code(exc)}")

    async def _tool_slack_activity(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("check Slack activity")
        if ctx.user_client is None:
            return _error("SLACK_USER_TOKEN is not configured (needs search:read)")
        owner_id = ctx.settings.owner_user_id
        query = str(args.get("query") or "").strip() or f"to:me OR <@{owner_id}>"
        try:
            limit = _int_arg(args, "limit", 10, 1, 20)
        except (TypeError, ValueError):
            limit = 10
        try:
            resp = await ctx.user_client.search_messages(
                query=query, count=limit, sort="timestamp", sort_dir="desc"
            )
            matches = ((resp.get("messages") or {}).get("matches") or [])[:limit]
            if not matches:
                return "no recent Slack activity matched."
            return _json(
                [
                    {
                        "text": (m.get("text") or "")[:500],
                        "user": m.get("user"),
                        "username": m.get("username"),
                        "channel": (m.get("channel") or {}).get("name"),
                        "channel_id": (m.get("channel") or {}).get("id"),
                        "permalink": m.get("permalink"),
                        "ts": m.get("ts"),
                    }
                    for m in matches
                ]
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"slack activity check failed: {error_code(exc)}")

    async def _get_google_token(self, ctx: ToolContext) -> str | None:
        return await google_access_token(ctx.db, ctx.settings)

    async def _tool_google_calendar(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Calendar")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "list").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        tz = tzinfo()
        now = datetime.now(tz)
        calendar = str(args.get("calendar_id") or "primary").strip() or "primary"
        cal = quote(calendar, safe="@")
        events_url = f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events"

        def event_summary(ev: dict[str, Any]) -> dict[str, Any]:
            attendees = [
                {
                    "email": a.get("email"),
                    "name": a.get("displayName"),
                    "response": a.get("responseStatus"),
                    "self": bool(a.get("self")),
                }
                for a in ev.get("attendees") or []
            ]
            start = ev.get("start") or {}
            end = ev.get("end") or {}
            return {
                "id": ev.get("id"),
                "summary": ev.get("summary") or "(no title)",
                "start": start.get("dateTime") or start.get("date"),
                "end": end.get("dateTime") or end.get("date"),
                "location": ev.get("location"),
                "link": ev.get("htmlLink"),
                "meet": ev.get("hangoutLink"),
                "recurrence": ev.get("recurrence"),
                "attendees": attendees,
            }

        if action == "calendars":
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(
                    "https://www.googleapis.com/calendar/v3/users/me/calendarList",
                    params={"maxResults": 100},
                )
            if resp.status_code != 200:
                return _google_api_error("Google Calendar", resp)
            items = (resp.json() or {}).get("items") or []
            return _json(
                [
                    {
                        "id": item.get("id"),
                        "summary": item.get("summary"),
                        "primary": bool(item.get("primary")),
                        "access": item.get("accessRole"),
                    }
                    for item in items
                ]
            )

        if action in {"list", "search"}:
            try:
                days = _int_arg(args, "days", 7, 1, 90)
            except (TypeError, ValueError):
                days = 7
            params: dict[str, Any] = {
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 25,
                "timeMin": now.isoformat(),
            }
            if action == "list":
                params["timeMax"] = (now + timedelta(days=days)).isoformat()
            query = str(args.get("query") or "").strip()
            if query:
                params["q"] = query
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(events_url, params=params)
            if resp.status_code != 200:
                return _google_api_error("Google Calendar", resp)
            items = (resp.json() or {}).get("items") or []
            if not items:
                return "no upcoming calendar events found."
            return _json([event_summary(ev) for ev in items])

        if action in {"create", "update"}:
            event_id = str(args.get("event_id") or "").strip()
            if action == "update" and not event_id:
                return _error("event_id is required to update an event")
            summary = str(args.get("summary") or "").strip()
            start_raw = str(args.get("start_time") or "").strip()
            end_raw = str(args.get("end_time") or "").strip()
            if action == "create" and (not summary or not start_raw):
                return _error("summary and start_time are required")

            body: dict[str, Any] = {}
            if summary:
                body["summary"] = summary
            if args.get("description") is not None:
                body["description"] = str(args.get("description") or "")
            if args.get("location") is not None:
                body["location"] = str(args.get("location") or "")

            start_dt = _calendar_datetime(start_raw, tz) if start_raw else None
            if start_raw and not start_dt:
                return _error(f"could not parse start_time: {start_raw!r}")
            end_dt = _calendar_datetime(end_raw, tz) if end_raw else None
            if end_raw and not end_dt:
                return _error(f"could not parse end_time: {end_raw!r}")
            if start_dt and not end_dt:
                end_dt = start_dt + timedelta(hours=1)
            if end_dt and not start_dt and action == "create":
                return _error("start_time is required when end_time is set")
            if start_dt and end_dt and end_dt <= start_dt:
                return _error("end_time must be after start_time")
            if start_dt:
                body["start"] = {"dateTime": start_dt.isoformat()}
            if end_dt:
                body["end"] = {"dateTime": end_dt.isoformat()}

            attendees = args.get("attendees")
            if isinstance(attendees, list) and attendees:
                body["attendees"] = [
                    {"email": str(a).strip()} for a in attendees if str(a).strip()
                ]

            recurrence = args.get("recurrence")
            if isinstance(recurrence, list) and recurrence:
                rules = [str(rule).strip() for rule in recurrence if str(rule).strip()]
                if rules:
                    body["recurrence"] = rules[:10]

            reminders = args.get("reminders")
            if isinstance(reminders, list) and reminders:
                minutes = []
                for value in reminders[:5]:
                    try:
                        minutes.append(max(0, min(40320, int(value))))
                    except (TypeError, ValueError):
                        continue
                if minutes:
                    body["reminders"] = {
                        "useDefault": False,
                        "overrides": [
                            {"method": "popup", "minutes": minute}
                            for minute in minutes
                        ],
                    }

            params: dict[str, Any] = {}
            wants_meet = action == "create" and bool(args.get("meet"))
            if wants_meet:
                body["conferenceData"] = {
                    "createRequest": {
                        "requestId": uuid.uuid4().hex,
                        "conferenceSolutionKey": {"type": "hangoutsMeet"},
                    }
                }
                params["conferenceDataVersion"] = "1"

            if action == "update" and not body:
                return _error(
                    "nothing to update; pass a summary, time, description, location, "
                    "attendees, recurrence, or reminders"
                )

            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                if action == "create":
                    resp = await http.post(events_url, params=params or None, json=body)
                else:
                    resp = await http.patch(
                        f"{events_url}/{quote(event_id, safe='')}",
                        params=params or None,
                        json=body,
                    )
            if resp.status_code not in {200, 201}:
                return _google_api_error("Google Calendar", resp)
            ev = resp.json() or {}
            when = ""
            ev_start = (ev.get("start") or {}).get("dateTime")
            if ev_start:
                when = f" at {ev_start}"
            meet = str(ev.get("hangoutLink") or "")
            meet_note = f" meet: {meet}" if meet else ""
            return (
                f"{'created' if action == 'create' else 'updated'} event "
                f"'{ev.get('summary') or summary}'{when} ({ev.get('htmlLink')}).{meet_note}"
            )

        if action == "rsvp":
            event_id = str(args.get("event_id") or "").strip()
            response = str(args.get("response") or "").lower().strip()
            if not event_id:
                return _error("event_id is required to rsvp")
            if response not in {"accepted", "declined", "tentative"}:
                return _error("response must be accepted, declined, or tentative")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                current = await http.get(f"{events_url}/{quote(event_id, safe='')}")
                if current.status_code != 200:
                    return _google_api_error("Google Calendar", current)
                event = current.json() or {}
                attendees = event.get("attendees") or []
                mine = next((a for a in attendees if a.get("self")), None)
                if mine is None:
                    return _error(
                        "you're the organizer of that event, so there's nothing to rsvp to"
                    )
                mine["responseStatus"] = response
                updated = await http.patch(
                    f"{events_url}/{quote(event_id, safe='')}",
                    params={"sendUpdates": "all"},
                    json={"attendees": attendees},
                )
            if updated.status_code != 200:
                return _google_api_error("Google Calendar", updated)
            title = event.get("summary") or "(no title)"
            return f"rsvp'd {response} to '{title}'."

        if action == "delete":
            event_id = str(args.get("event_id") or "").strip()
            if not event_id:
                return _error("event_id is required to delete an event")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.delete(f"{events_url}/{quote(event_id, safe='')}")
            if resp.status_code not in {200, 204}:
                return _google_api_error("Google Calendar", resp)
            return f"deleted calendar event `{inline_code(str(event_id))}`."

        if action in {"freebusy", "find_slot"}:
            try:
                days = _int_arg(args, "days", 1, 1, 90)
            except (TypeError, ValueError):
                days = 1
            window_end = now + timedelta(days=days)
            body = {
                "timeMin": now.isoformat(),
                "timeMax": window_end.isoformat(),
                "items": [{"id": calendar}],
            }
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.post(
                    "https://www.googleapis.com/calendar/v3/freeBusy",
                    json=body,
                )
            if resp.status_code != 200:
                return _google_api_error("Google Calendar", resp)
            busy = (
                ((resp.json() or {}).get("calendars") or {}).get(calendar) or {}
            ).get("busy") or []
            if action == "freebusy":
                if not busy:
                    return f"no busy blocks in the next {days} day(s)."
                return _json({"window_days": days, "busy": busy})

            try:
                duration = _int_arg(args, "duration", 30, 15, 240)
            except (TypeError, ValueError):
                duration = 30
            try:
                start_hour = _int_arg(args, "start_hour", 9, 0, 23)
                end_hour = max(start_hour + 1, _int_arg(args, "end_hour", 18, 0, 24))
            except (TypeError, ValueError):
                start_hour, end_hour = 9, 18

            blocks: list[tuple[datetime, datetime]] = []
            for block in busy:
                try:
                    block_start = datetime.fromisoformat(
                        str(block.get("start") or "").replace("Z", "+00:00")
                    )
                    block_end = datetime.fromisoformat(
                        str(block.get("end") or "").replace("Z", "+00:00")
                    )
                except ValueError:
                    continue
                if block_start.tzinfo is None:
                    block_start = block_start.replace(tzinfo=tz)
                if block_end.tzinfo is None:
                    block_end = block_end.replace(tzinfo=tz)
                blocks.append((block_start, block_end))

            slots = _free_slots(
                now,
                days=days,
                duration=duration,
                start_hour=start_hour,
                end_hour=end_hour,
                blocks=blocks,
                tz=tz,
            )
            if not slots:
                return (
                    f"no free {duration}-minute slots between {start_hour}:00 and "
                    f"{end_hour}:00 in the next {days} day(s)."
                )
            return _json({"duration_minutes": duration, "slots": slots})

        return _error(f"unknown google_calendar action: {action}")

    async def _tool_gmail(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Gmail")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "list").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://gmail.googleapis.com/gmail/v1/users/me"

        def header_map(data: dict[str, Any]) -> dict[str, str]:
            payload = data.get("payload") or {}
            return {
                str(h.get("name") or "").lower(): str(h.get("value") or "")
                for h in payload.get("headers") or []
                if isinstance(h, dict)
            }

        def attachments_of(payload: dict[str, Any]) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []

            def walk(part: dict[str, Any]) -> None:
                body = part.get("body") or {}
                if body.get("attachmentId"):
                    found.append(
                        {
                            "filename": part.get("filename") or "(unnamed)",
                            "mime_type": part.get("mimeType") or "",
                            "size": body.get("size") or 0,
                            "attachment_id": body.get("attachmentId"),
                        }
                    )
                for sub in part.get("parts") or []:
                    if isinstance(sub, dict):
                        walk(sub)

            walk(payload)
            return found

        def build_message(
            *, to: str, subject: str, body: str, headers_in: dict[str, str]
        ) -> EmailMessage:
            msg = EmailMessage()
            if to:
                msg["To"] = to
            msg["Subject"] = subject
            message_id = headers_in.get("message-id", "").strip()
            references = headers_in.get("references", "").strip()
            if message_id:
                msg["In-Reply-To"] = message_id
                references = f"{references} {message_id}".strip()
            if references:
                msg["References"] = references
            msg.set_content(body)
            return msg

        if action in {"list", "search"}:
            query = str(args.get("query") or ("is:unread" if action == "list" else "")).strip()
            try:
                limit = _int_arg(args, "limit", 5, 1, 20)
            except (TypeError, ValueError):
                limit = 5
            params: dict[str, Any] = {"maxResults": limit}
            if query:
                params["q"] = query
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(f"{base}/messages", params=params)
                if resp.status_code != 200:
                    return _google_api_error("Gmail", resp)
                msgs = resp.json().get("messages") or []
                if not msgs:
                    return "no matching Gmail messages found."
                results = []
                for m in msgs[:limit]:
                    detail = await http.get(
                        f"{base}/messages/{m['id']}",
                        params={
                            "format": "metadata",
                            "metadataHeaders": ["Subject", "From", "Date"],
                        },
                    )
                    if detail.status_code != 200:
                        continue
                    data = detail.json()
                    hdrs = header_map(data)
                    results.append(
                        {
                            "id": m["id"],
                            "thread_id": data.get("threadId"),
                            "from": hdrs.get("from", ""),
                            "subject": hdrs.get("subject", "(no subject)"),
                            "date": hdrs.get("date", ""),
                            "snippet": html.unescape(data.get("snippet") or "")[:300],
                        }
                    )
            return _json(results)

        if action == "read":
            msg_id = str(args.get("message_id") or "").strip()
            if not msg_id:
                return _error("message_id is required")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                status, data = await _get_json_capped(
                    http, f"{base}/messages/{quote(msg_id)}", params={"format": "full"}
                )
            if status != 200:
                return _error(f"gmail read failed (HTTP {status})")
            if data is None:
                return _error("that email is too large to read whole; search for a snippet instead")
            payload = data.get("payload") or {}
            hdrs = header_map(data)

            def _extract_body(part: dict[str, Any]) -> str:
                if part.get("mimeType") == "text/plain" and (part.get("body") or {}).get("data"):
                    raw_b = part["body"]["data"]
                    return base64.urlsafe_b64decode(raw_b + "===").decode("utf-8", errors="replace")
                for sub in part.get("parts") or []:
                    found = _extract_body(sub)
                    if found:
                        return found
                raw_b = (part.get("body") or {}).get("data")
                if raw_b:
                    txt = base64.urlsafe_b64decode(raw_b + "===").decode("utf-8", errors="replace")
                    if "html" in (part.get("mimeType") or ""):
                        parser = _TextExtractor()
                        parser.feed(txt[:30000])
                        return "".join(parser.parts)
                    return txt
                return ""

            body_text = _extract_body(payload) or html.unescape(data.get("snippet") or "")
            return _json(
                {
                    "id": msg_id,
                    "thread_id": data.get("threadId"),
                    "from": hdrs.get("from", ""),
                    "to": hdrs.get("to", ""),
                    "subject": hdrs.get("subject", ""),
                    "date": hdrs.get("date", ""),
                    "body": body_text[:4000],
                    "attachments": attachments_of(payload),
                }
            )

        if action in {"send", "reply"}:
            body = str(args.get("body") or "").strip()
            if not body:
                return _error("body is required")
            msg_id = str(args.get("message_id") or "").strip()
            thread_id = ""
            headers_in: dict[str, str] = {}
            if action == "reply":
                if not msg_id:
                    return _error("message_id is required to reply")
                async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                    original = await http.get(
                        f"{base}/messages/{quote(msg_id)}",
                        params={
                            "format": "metadata",
                            "metadataHeaders": [
                                "Subject",
                                "From",
                                "Message-ID",
                                "References",
                            ],
                        },
                    )
                if original.status_code != 200:
                    return _google_api_error("Gmail", original)
                data = original.json() or {}
                headers_in = header_map(data)
                thread_id = str(data.get("threadId") or "")
                to = parseaddr(headers_in.get("from", ""))[1]
                if not to:
                    return _error("could not read the sender of that message")
                subject = headers_in.get("subject", "")
                if not subject.lower().startswith("re:"):
                    subject = f"Re: {subject}"
            else:
                to = str(args.get("to") or "").strip()
                subject = str(args.get("subject") or "").strip()
                if not to or not subject:
                    return _error("to, subject, and body are required to send email")
            msg = build_message(
                to=to, subject=subject, body=body, headers_in=headers_in
            )
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
            payload: dict[str, Any] = {"raw": raw}
            if thread_id:
                payload["threadId"] = thread_id
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.post(f"{base}/messages/send", json=payload)
            if resp.status_code not in {200, 201}:
                return _google_api_error("Gmail", resp)
            if action == "reply":
                return (
                    f"replied to '{subject}' (id {resp.json().get('id')}, "
                    f"thread {thread_id or 'new'})."
                )
            return f"sent email to {to} with subject '{subject}' (id {resp.json().get('id')})."

        if action == "draft":
            body = str(args.get("body") or "").strip()
            if not body:
                return _error("body is required")
            msg_id = str(args.get("message_id") or "").strip()
            headers_in: dict[str, str] = {}
            thread_id = ""
            if msg_id:
                async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                    original = await http.get(
                        f"{base}/messages/{quote(msg_id)}",
                        params={
                            "format": "metadata",
                            "metadataHeaders": [
                                "Subject",
                                "From",
                                "Message-ID",
                                "References",
                            ],
                        },
                    )
                if original.status_code != 200:
                    return _google_api_error("Gmail", original)
                data = original.json() or {}
                headers_in = header_map(data)
                thread_id = str(data.get("threadId") or "")
                to = parseaddr(headers_in.get("from", ""))[1]
                if not to:
                    return _error("could not read the sender of that message")
                subject = headers_in.get("subject", "")
                if not subject.lower().startswith("re:"):
                    subject = f"Re: {subject}"
            else:
                to = str(args.get("to") or "").strip()
                subject = str(args.get("subject") or "").strip()
                if not to or not subject:
                    return _error("to, subject, and body are required to draft")
            msg = build_message(
                to=to, subject=subject, body=body, headers_in=headers_in
            )
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
            message: dict[str, Any] = {"raw": raw}
            if thread_id:
                message["threadId"] = thread_id
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.post(f"{base}/drafts", json={"message": message})
            if resp.status_code not in {200, 201}:
                return _google_api_error("Gmail", resp)
            draft = resp.json() or {}
            return (
                f"saved a draft to {to} with subject '{subject}' "
                f"(draft {draft.get('id')}). open Gmail to review and send it."
            )

        if action == "labels":
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(f"{base}/labels")
            if resp.status_code != 200:
                return _google_api_error("Gmail", resp)
            labels = (resp.json() or {}).get("labels") or []
            return _json(
                [
                    {
                        "id": label.get("id"),
                        "name": label.get("name"),
                        "type": label.get("type"),
                    }
                    for label in labels
                ]
            )

        def _gmail_ids() -> list[str]:
            ids: list[str] = []
            single = str(args.get("message_id") or "").strip()
            if single:
                ids.append(single)
            for item in args.get("message_ids") or []:
                text = str(item or "").strip()
                if text and text not in ids:
                    ids.append(text)
            return ids[:100]

        if action in {"label", "star", "unstar", "move"}:
            ids = _gmail_ids()
            if not ids:
                return _error("message_id (or message_ids) is required")
            if action == "star":
                wanted = "STARRED"
            elif action == "unstar":
                wanted = "STARRED"
            elif action == "move":
                wanted = str(args.get("label") or "").strip()
                if not wanted:
                    return _error("label is required to move")
            else:
                wanted = str(args.get("label") or "").strip()
                if not wanted and action not in {"star", "unstar"}:
                    return _error("label is required")
            if action in {"star", "unstar"}:
                wanted = "STARRED"
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                labels_resp = await http.get(f"{base}/labels")
                if labels_resp.status_code != 200:
                    return _google_api_error("Gmail", labels_resp)
                labels = (labels_resp.json() or {}).get("labels") or []
                label_id = ""
                for label in labels:
                    if wanted.lower() in {
                        str(label.get("id") or "").lower(),
                        str(label.get("name") or "").lower(),
                    }:
                        label_id = str(label.get("id") or "")
                        break
                if not label_id:
                    return _error(f"no Gmail label named {wanted!r}")
                adding = action != "unstar"
                if action in {"star", "unstar"}:
                    adding = action == "star"
                add_ids: list[str] = [label_id] if adding else []
                remove_ids: list[str] = [] if adding else [label_id]
                if action == "move":
                    add_ids = [label_id]
                    remove_ids = ["INBOX"]
                body = {"ids": ids}
                if add_ids:
                    body["addLabelIds"] = add_ids
                if remove_ids:
                    body["removeLabelIds"] = remove_ids
                if len(ids) == 1:
                    body2 = {k: v for k, v in body.items() if k != "ids"}
                    resp = await http.post(
                        f"{base}/messages/{quote(ids[0])}/modify", json=body2
                    )
                else:
                    resp = await http.post(f"{base}/messages/batchModify", json=body)
            if resp.status_code != 200:
                return _google_api_error("Gmail", resp)
            noun = "messages" if len(ids) > 1 else "message"
            return f"updated {len(ids)} {noun}: {action} {wanted}."

        if action in {"archive", "mark_read", "mark_unread", "trash", "untrash"}:
            ids = _gmail_ids()
            if not ids:
                return _error("message_id (or message_ids) is required")
            body: dict[str, Any] = {"ids": ids}
            if action == "archive":
                body["removeLabelIds"] = ["INBOX"]
            elif action == "mark_read":
                body["removeLabelIds"] = ["UNREAD"]
            elif action == "mark_unread":
                body["addLabelIds"] = ["UNREAD"]
            elif action == "trash":
                body["addLabelIds"] = ["TRASH"]
                body["removeLabelIds"] = ["INBOX"]
            else:
                body["removeLabelIds"] = ["TRASH"]
                body["addLabelIds"] = ["INBOX"]
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                if len(ids) == 1:
                    body2 = {k: v for k, v in body.items() if k != "ids"}
                    resp = await http.post(
                        f"{base}/messages/{quote(ids[0])}/modify", json=body2
                    )
                else:
                    resp = await http.post(f"{base}/messages/batchModify", json=body)
            if resp.status_code not in {200, 204}:
                return _google_api_error("Gmail", resp)
            verb = {
                "archive": "archived",
                "mark_read": "marked read",
                "mark_unread": "marked unread",
                "trash": "trashed",
                "untrash": "restored",
            }[action]
            noun = "messages" if len(ids) > 1 else "message"
            return f"{verb} {len(ids)} {noun}."

        if action == "delete":
            ids = _gmail_ids()
            if not ids:
                return _error("message_id (or message_ids) is required")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                if len(ids) == 1:
                    resp = await http.delete(f"{base}/messages/{quote(ids[0])}")
                else:
                    resp = await http.post(
                        f"{base}/messages/batchDelete", json={"ids": ids}
                    )
            if resp.status_code not in {200, 204}:
                return _google_api_error("Gmail", resp)
            noun = "messages" if len(ids) > 1 else "message"
            return f"permanently deleted {len(ids)} {noun}."

        if action == "attachment":
            if not ctx.is_dm:
                return _error("attachments can only be saved in a direct message")
            msg_id = str(args.get("message_id") or "").strip()
            if not msg_id:
                return _error("message_id is required")
            workspace = str(args.get("workspace") or "").strip()
            if not workspace:
                return _error(
                    "workspace is required; create one first with `sandbox` action='create'"
                )
            wanted_id = str(args.get("attachment_id") or "").strip()
            wanted_name = str(args.get("filename") or "").strip().lower()
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                status, msg_data = await _get_json_capped(
                    http,
                    f"{base}/messages/{quote(msg_id)}",
                    params={"format": "full"},
                )
                if status != 200:
                    return _error(f"gmail read failed (HTTP {status})")
                if msg_data is None:
                    return _error(
                        "that email is too large to inspect; search for a snippet instead"
                    )
                attachments = attachments_of((msg_data or {}).get("payload") or {})
                if not attachments:
                    return "that message has no attachments."
                chosen = None
                for attachment in attachments:
                    if wanted_id and attachment["attachment_id"] == wanted_id:
                        chosen = attachment
                        break
                    if wanted_name and wanted_name in attachment["filename"].lower():
                        chosen = attachment
                        break
                if chosen is None and not wanted_id and not wanted_name and len(attachments) == 1:
                    chosen = attachments[0]
                if chosen is None:
                    return _json(
                        {
                            "attachments": attachments,
                            "hint": "pass attachment_id or filename to save one",
                        }
                    )
                # base64 inflates ~4/3, so 16MB of JSON covers the 10MB sandbox cap
                raw_status, raw_data = await _get_json_capped(
                    http,
                    f"{base}/messages/{quote(msg_id)}/attachments/"
                    f"{quote(str(chosen['attachment_id']))}",
                    max_bytes=16_000_000,
                )
            if raw_status != 200:
                return _error(f"gmail attachment download failed (HTTP {raw_status})")
            if raw_data is None:
                return _error(
                    f"'{chosen['filename']}' is too large to download (over ~12MB)"
                )
            encoded = str((raw_data or {}).get("data") or "")
            try:
                blob = base64.urlsafe_b64decode(encoded + "===")
            except Exception:  # noqa: BLE001
                return _error("Gmail returned an unreadable attachment")
            path = str(args.get("path") or chosen["filename"] or "attachment").lstrip("/")
            try:
                saved = self._sandbox(ctx).write_bytes(
                    workspace, path, blob, max_bytes=10_000_000
                )
            except SandboxError as exc:
                return _error(str(exc))
            return (
                f"saved '{chosen['filename']}' from Gmail into sandbox workspace "
                f"'{workspace}': {saved}."
            )

        return _error(f"unknown gmail action: {action}")

    @staticmethod
    def _google_file_id(raw: str) -> str:
        """Accept a Drive/Docs/Sheets URL or a bare id."""
        value = str(raw or "").strip()
        match = re.search(r"/(?:d|folders)/([A-Za-z0-9_-]{10,})", value)
        if not match:
            match = re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", value)
        return match.group(1) if match else value

    @staticmethod
    def _google_values(raw: Any) -> list[list[str]]:
        """Normalize model-supplied rows into the Sheets API's 2-D string form."""
        if not isinstance(raw, list):
            return []
        rows: list[list[str]] = []
        for row in raw[:1000]:
            if isinstance(row, list):
                rows.append(["" if cell is None else str(cell) for cell in row[:50]])
            else:
                rows.append(["" if row is None else str(row)])
        return rows

    async def _tool_google_drive(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Drive")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "list").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}

        if action in {"list", "search"}:
            query_str = str(args.get("query") or "").strip()
            try:
                limit = _int_arg(args, "limit", 10, 1, 25)
            except (TypeError, ValueError):
                limit = 10
            if query_str:
                q_esc = query_str.replace("\\", "\\\\").replace("'", "\\'")
                q = f"(name contains '{q_esc}' or fullText contains '{q_esc}') and trashed = false"
            else:
                q = "trashed = false"
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(
                    "https://www.googleapis.com/drive/v3/files",
                    params={
                        "q": q,
                        "pageSize": limit,
                        "orderBy": "modifiedTime desc",
                        "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
                    },
                )
            if resp.status_code != 200:
                return _error(f"drive API error ({resp.status_code}): {redact_error(resp.text, 300)}")
            files = resp.json().get("files") or []
            if not files:
                return "no matching Drive files found."
            return _json(files)

        if action == "read":
            file_id = self._google_file_id(str(args.get("file_id") or ""))
            if not file_id:
                return _error("file_id is required")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                meta = await http.get(
                    f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}",
                    params={"fields": "id,name,mimeType"},
                )
                if meta.status_code != 200:
                    return _error(f"drive metadata error ({meta.status_code}): {redact_error(meta.text, 300)}")
                info = meta.json()
                mime = info.get("mimeType") or ""
                export_map = {
                    "application/vnd.google-apps.document": "text/plain",
                    "application/vnd.google-apps.spreadsheet": "text/csv",
                    "application/vnd.google-apps.presentation": "text/plain",
                }
                # Stream with a cap: a non-streaming GET would buffer a whole
                # (potentially huge) Drive file before the [:6000] truncation.
                if mime in export_map:
                    url = f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}/export"
                    params = {"mimeType": export_map[mime]}
                elif mime.startswith("application/vnd.google-apps."):
                    return _error(f"cannot export Google workspace file of type {mime}")
                else:
                    url = f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}"
                    params = {"alt": "media"}
                from urllib.parse import urlencode

                status, body, _ = await _download_capped(
                    http, f"{url}?{urlencode(params)}", MAX_DRIVE_READ_BYTES
                )
            if status != 200 or body is None:
                return _error(f"drive read error ({status})" + (": too large" if body is None else ""))
            return _json({
                "id": info.get("id"),
                "name": info.get("name"),
                "mimeType": mime,
                "content": body.decode("utf-8", errors="replace")[:6000],
            })

        if action == "upload":
            url = str(args.get("url") or "").strip()
            text = args.get("content")
            name = str(args.get("name") or "").strip()
            mime = str(args.get("mime_type") or "").strip()
            folder = self._google_file_id(str(args.get("folder_id") or ""))

            data: bytes | None = None
            if isinstance(text, str) and text.strip():
                data = text.encode("utf-8")
                if not mime:
                    mime = "text/markdown" if name.lower().endswith(".md") else "text/plain"
            elif url:
                parsed = urlparse(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    return _error("only public http(s) urls are allowed")
                slack = is_slack_file_url(url)
                if slack and parsed.hostname != "files.slack.com":
                    # A copied Slack link points at the file page, not the bytes.
                    match = re.search(r"/files/[^/]+/([A-Za-z0-9]{6,})(?:/|$)", url)
                    if match:
                        try:
                            client = ctx.bot_client or ctx.client
                            info = await client.files_info(file=match.group(1))
                        except Exception as exc:  # noqa: BLE001
                            return _error(
                                f"couldn't read that Slack file: {error_code(exc)}"
                            )
                        file_info = (info or {}).get("file") or {}
                        resolved = str(
                            file_info.get("url_private_download")
                            or file_info.get("url_private")
                            or ""
                        )
                        if not resolved:
                            return _error("that Slack file has no downloadable URL")
                        url = resolved
                        parsed = urlparse(url)
                if not slack and await self._is_private_host(parsed.hostname):
                    return _error("that host resolves to a private address")
                download_headers: dict[str, str] = {}
                if slack:
                    slack_token = str(
                        getattr(ctx.settings, "slack_bot_token", "") or ""
                    )
                    if not slack_token:
                        bot_client = ctx.bot_client or ctx.client
                        slack_token = str(getattr(bot_client, "token", "") or "")
                    if slack_token:
                        download_headers["Authorization"] = f"Bearer {slack_token}"
                if slack:
                    client = httpx.AsyncClient(
                        timeout=30,
                        follow_redirects=True,
                        event_hooks={"request": [slack_host_filter]},
                    )
                else:
                    client = public_http(timeout=30, follow_redirects=True)
                try:
                    async with client as http:
                        status, body, resp_headers = await _download_capped(
                            http, url, 20 * 1024 * 1024, headers=download_headers
                        )
                except Exception as exc:  # noqa: BLE001
                    return _error(f"could not download that file: {redact_error(str(exc), 160)}")
                if status != 200 or not body:
                    return _error(f"could not download that file (HTTP {status})")
                if _looks_like_html(body, resp_headers):
                    return _error(
                        "that URL returned a web page, not a file. use the file's "
                        "download URL (files.slack.com/...) or pass text as content"
                    )
                data = body
                if not mime:
                    mime = str(resp_headers.get("content-type") or "").split(";")[0].strip()
                if not name:
                    name = Path(unquote(parsed.path)).name or "upload"
            else:
                return _error("upload needs a url or content")

            name = name or "upload"
            mime = mime or "application/octet-stream"
            meta: dict[str, Any] = {"name": name, "mimeType": mime}
            if folder:
                meta["parents"] = [folder]

            share_note = ""
            async with httpx.AsyncClient(timeout=120, headers=headers) as http:
                started = await http.post(
                    "https://www.googleapis.com/upload/drive/v3/files",
                    params={"uploadType": "resumable", "fields": "id,name,webViewLink"},
                    json=meta,
                    headers={
                        "X-Upload-Content-Type": mime,
                        "X-Upload-Content-Length": str(len(data)),
                    },
                )
                location = started.headers.get("location") or ""
                if started.status_code not in {200, 201} or not location:
                    return _google_api_error("Google Drive upload", started)
                uploaded = await http.put(
                    location, content=data, headers={"Content-Type": mime}
                )
                if uploaded.status_code not in {200, 201}:
                    return _google_api_error("Google Drive upload", uploaded)
                info = uploaded.json() or {}
                file_id = str(info.get("id") or "")
                if not file_id:
                    return _error("drive upload did not return a file id")
                if bool(args.get("share")):
                    perm = await http.post(
                        f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}/permissions",
                        params={"fields": "id"},
                        json={"role": "reader", "type": "anyone"},
                    )
                    if perm.status_code not in {200, 201}:
                        share_note = f" sharing failed ({perm.status_code})"
            link = info.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"
            return f"uploaded '{name}' to Drive ({link}){share_note}."

        if action == "share":
            file_id = self._google_file_id(str(args.get("file_id") or ""))
            if not file_id:
                return _error("file_id is required")
            role = str(args.get("role") or "reader").lower().strip()
            if role not in {"reader", "commenter", "writer"}:
                role = "reader"
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.post(
                    f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}/permissions",
                    params={"fields": "id"},
                    json={"role": role, "type": "anyone"},
                )
                if resp.status_code not in {200, 201}:
                    return _google_api_error("Google Drive share", resp)
                meta = await http.get(
                    f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}",
                    params={"fields": "name,webViewLink"},
                )
            info = meta.json() if meta.status_code == 200 else {}
            link = info.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"
            return f"anyone with the link can view '{info.get('name') or file_id}': {link}"

        return _error(f"unknown google_drive action: {action}")

    async def _tool_google_docs(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Docs")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "read").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://docs.googleapis.com/v1/documents"

        if action == "create":
            title = str(args.get("title") or "").strip() or "untitled"
            content = str(args.get("content") or "")
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                created = await http.post(base, json={"title": title})
                if created.status_code != 200:
                    return _google_api_error("Google Docs", created)
                doc_id = str((created.json() or {}).get("documentId") or "")
                if content:
                    inserted = await http.post(
                        f"{base}/{quote(doc_id)}:batchUpdate",
                        json={
                            "requests": [
                                {"insertText": {"location": {"index": 1}, "text": content}}
                            ]
                        },
                    )
                    if inserted.status_code != 200:
                        return _error(
                            "doc created but writing it failed "
                            f"({inserted.status_code}): {redact_error(inserted.text, 300)}"
                        )
            link = f"https://docs.google.com/document/d/{doc_id}/edit"
            return f"created Google Doc '{title}' ({link})."

        doc_id = self._google_file_id(str(args.get("document_id") or ""))
        if not doc_id:
            return _error("document_id is required")

        if action == "append":
            content = str(args.get("content") or "")
            if not content:
                return _error("content is required to append")
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                doc = await http.get(
                    f"{base}/{quote(doc_id)}",
                    params={"fields": "body(content(endIndex))"},
                )
                if doc.status_code != 200:
                    return _google_api_error("Google Docs", doc)
                end = 1
                for element in ((doc.json() or {}).get("body") or {}).get("content") or []:
                    try:
                        end = max(end, int(element.get("endIndex") or 1))
                    except (TypeError, ValueError):
                        continue
                updated = await http.post(
                    f"{base}/{quote(doc_id)}:batchUpdate",
                    json={
                        "requests": [
                            {
                                "insertText": {
                                    "location": {"index": max(1, end - 1)},
                                    "text": content,
                                }
                            }
                        ]
                    },
                )
            if updated.status_code != 200:
                return _google_api_error("Google Docs", updated)
            return (
                "appended to the doc "
                f"(https://docs.google.com/document/d/{doc_id}/edit)."
            )

        if action == "read":
            try:
                max_chars = _int_arg(args, "max_chars", 6000, 200, 20000)
            except (TypeError, ValueError):
                max_chars = 6000
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                status, data = await _get_json_capped(http, f"{base}/{quote(doc_id)}")
            if status != 200:
                return _error(f"google docs read failed (HTTP {status})")
            if data is None:
                return _error("that document is too large to read whole")
            data = data or {}
            text = _docs_text((data.get("body") or {}).get("content") or [])
            return _json(
                {
                    "document_id": doc_id,
                    "title": data.get("title") or "",
                    "text": text[:max_chars],
                }
            )

        return _error(f"unknown google_docs action: {action}")

    async def _tool_google_sheets(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Sheets")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "read").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://sheets.googleapis.com/v4/spreadsheets"
        allow_formulas = bool(args.get("allow_formulas"))

        def input_rows(raw: Any) -> list[list[str]]:
            rows = self._google_values(raw)
            if allow_formulas:
                return rows
            return [[_sheet_safe(cell) for cell in row] for row in rows]

        if action == "create":
            title = str(args.get("title") or "").strip() or "untitled"
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                created = await http.post(base, json={"properties": {"title": title}})
                if created.status_code != 200:
                    return _google_api_error("Google Sheets", created)
                data = created.json() or {}
                sheet_id = str(data.get("spreadsheetId") or "")
                link = data.get("spreadsheetUrl") or (
                    f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
                )
                values = input_rows(args.get("values"))
                if values:
                    wrote = await http.put(
                        f"{base}/{quote(sheet_id)}/values/A1",
                        params={"valueInputOption": "USER_ENTERED"},
                        json={"values": values},
                    )
                    if wrote.status_code != 200:
                        return _error(
                            "sheet created but writing headers failed "
                            f"({wrote.status_code}): {redact_error(wrote.text, 300)}"
                        )
            return f"created spreadsheet '{title}' ({link})."

        sheet_id = self._google_file_id(str(args.get("spreadsheet_id") or ""))
        if not sheet_id:
            return _error("spreadsheet_id is required")
        rng = str(args.get("range") or "").strip()

        if action == "read":
            target = rng or "A1:Z1000"
            url = f"{base}/{quote(sheet_id)}/values/{quote(target, safe='!:')}"
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                status, data = await _get_json_capped(
                    http, url, params={"majorDimension": "ROWS"}
                )
            if status != 200:
                return _error(f"google sheets read failed (HTTP {status})")
            if data is None:
                return _error("that range response is too large; narrow the range")
            values = data.get("values") or []
            return _json(
                {
                    "spreadsheet_id": sheet_id,
                    "range": data.get("range") or target,
                    "rows": len(values),
                    "values": values[:200],
                }
            )

        if action in {"append", "update"}:
            values = input_rows(args.get("values"))
            if not values:
                return _error("values is required: a list of rows, e.g. [[\"a\", \"b\"]]")
            target = rng or "A1"
            if action == "append":
                url = f"{base}/{quote(sheet_id)}/values/{quote(target, safe='!:')}:append"
                params = {
                    "valueInputOption": "USER_ENTERED",
                    "insertDataOption": "INSERT_ROWS",
                }
                async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                    resp = await http.post(url, params=params, json={"values": values})
                if resp.status_code != 200:
                    return _google_api_error("Google Sheets", resp)
                updates = (resp.json() or {}).get("updates") or {}
                return (
                    f"appended {len(values)} row(s) to {updates.get('updatedRange') or target} "
                    f"(https://docs.google.com/spreadsheets/d/{sheet_id}/edit)."
                )
            url = f"{base}/{quote(sheet_id)}/values/{quote(target, safe='!:')}"
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                resp = await http.put(
                    url,
                    params={"valueInputOption": "USER_ENTERED"},
                    json={"values": values},
                )
            if resp.status_code != 200:
                return _google_api_error("Google Sheets", resp)
            updated = (resp.json() or {}).get("updatedRange") or target
            return (
                f"updated {updated} with {len(values)} row(s) "
                f"(https://docs.google.com/spreadsheets/d/{sheet_id}/edit)."
            )

        return _error(f"unknown google_sheets action: {action}")

    async def _tool_google_tasks(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Tasks")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "list").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://tasks.googleapis.com/tasks/v1/users/@me/lists"

        if action == "lists":
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(base, params={"maxResults": 100})
            if resp.status_code != 200:
                return _google_api_error("Google Tasks", resp)
            items = (resp.json() or {}).get("items") or []
            return _json(
                [{"id": item.get("id"), "title": item.get("title")} for item in items]
            )

        list_id = str(args.get("tasklist_id") or "").strip() or "@default"
        list_url = f"{base}/{quote(list_id, safe='@')}"

        if action == "list":
            params = {
                "maxResults": 50,
                "showCompleted": "true" if bool(args.get("show_completed")) else "false",
            }
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.get(f"{list_url}/tasks", params=params)
            if resp.status_code != 200:
                return _google_api_error("Google Tasks", resp)
            items = (resp.json() or {}).get("items") or []
            if not items:
                return "no Google Tasks found."
            return _json(
                [
                    {
                        "id": item.get("id"),
                        "title": item.get("title"),
                        "due": item.get("due"),
                        "status": item.get("status"),
                        "notes": (item.get("notes") or "")[:200],
                    }
                    for item in items
                ]
            )

        if action == "add":
            title = str(args.get("title") or "").strip()
            if not title:
                return _error("title is required to add a task")
            body: dict[str, Any] = {"title": title}
            notes = str(args.get("notes") or "").strip()
            if notes:
                body["notes"] = notes
            due = str(args.get("due") or "").strip()
            if due:
                body["due"] = _task_due(due)
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                resp = await http.post(f"{list_url}/tasks", json=body)
            if resp.status_code not in {200, 201}:
                return _google_api_error("Google Tasks", resp)
            item = resp.json() or {}
            when = f" due {item.get('due')}" if item.get("due") else ""
            return f"added Google Task '{item.get('title') or title}'{when} (id {item.get('id')})."

        if action in {"complete", "delete"}:
            task_id = str(args.get("task_id") or "").strip()
            if not task_id:
                return _error("task_id is required")
            async with httpx.AsyncClient(timeout=15, headers=headers) as http:
                if action == "complete":
                    resp = await http.patch(
                        f"{list_url}/tasks/{quote(task_id)}", json={"status": "completed"}
                    )
                else:
                    resp = await http.delete(f"{list_url}/tasks/{quote(task_id)}")
            if action == "complete":
                if resp.status_code != 200:
                    return _google_api_error("Google Tasks", resp)
                return f"completed Google Task '{((resp.json() or {}).get('title')) or task_id}'."
            if resp.status_code not in {200, 204}:
                return _google_api_error("Google Tasks", resp)
            return f"deleted Google Task `{inline_code(str(task_id))}`."

        return _error(f"unknown google_tasks action: {action}")

    async def _tool_google_contacts(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Contacts")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")
        try:
            limit = _int_arg(args, "limit", 10, 1, 30)
        except (TypeError, ValueError):
            limit = 10
        headers = {"Authorization": f"Bearer {token}"}
        url = "https://people.googleapis.com/v1/people:searchContacts"
        async with httpx.AsyncClient(timeout=15, headers=headers) as http:
            # Google asks for a warmup query before searching its contacts cache.
            await http.get(
                url, params={"query": "", "readMask": "names", "pageSize": "1"}
            )
            resp = await http.get(
                url,
                params={
                    "query": query,
                    "readMask": "names,emailAddresses",
                    "pageSize": str(limit),
                },
            )
        if resp.status_code != 200:
            return _google_api_error("Google Contacts", resp)
        results = (resp.json() or {}).get("results") or []
        contacts = []
        for result in results:
            person = (result or {}).get("person") or {}
            names = person.get("names") or []
            name = str((names[0] if names else {}).get("displayName") or "")
            emails = [
                str(item.get("value") or "")
                for item in person.get("emailAddresses") or []
                if item.get("value")
            ]
            if name or emails:
                contacts.append({"name": name, "emails": emails})
        if not contacts:
            return f"no Google contacts matched {query!r}."
        return _json(contacts)

    async def _tool_google_slides(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Slides")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "read").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://slides.googleapis.com/v1/presentations"

        def slide_text(slide: dict[str, Any]) -> str:
            parts: list[str] = []
            for element in slide.get("pageElements") or []:
                shape = element.get("shape") or {}
                for text_element in (shape.get("text") or {}).get("textElements") or []:
                    run = text_element.get("textRun") or {}
                    content = run.get("content")
                    if isinstance(content, str):
                        parts.append(content)
            return "".join(parts).strip()

        if action == "read":
            presentation_id = self._google_file_id(
                str(args.get("presentation_id") or args.get("file_id") or "")
            )
            if not presentation_id:
                return _error("presentation_id is required")
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                resp = await http.get(f"{base}/{quote(presentation_id)}")
            if resp.status_code != 200:
                return _google_api_error("Google Slides", resp)
            data = resp.json() or {}
            slides = data.get("slides") or []
            return _json(
                {
                    "presentation_id": presentation_id,
                    "title": data.get("title") or "",
                    "slides": [
                        {"index": index + 1, "text": slide_text(slide)}
                        for index, slide in enumerate(slides)
                    ],
                }
            )

        if action == "create":
            title = str(args.get("title") or "").strip() or "untitled deck"
            raw_slides = args.get("slides")
            wanted = raw_slides if isinstance(raw_slides, list) else []
            wanted = [
                {
                    "title": str(item.get("title") or "").strip(),
                    "body": str(item.get("body") or "").strip(),
                }
                for item in wanted[:30]
                if isinstance(item, dict)
            ]
            async with httpx.AsyncClient(timeout=20, headers=headers) as http:
                created = await http.post(base, json={"title": title})
                if created.status_code != 200:
                    return _google_api_error("Google Slides", created)
                data = created.json() or {}
                presentation_id = str(data.get("presentationId") or "")
                # The default title slide is the deck cover; the requested slides
                # are added after it.
                extra = wanted
                if extra:
                    requests = [
                        {
                            "createSlide": {
                                "slideLayoutReference": {
                                    "predefinedLayout": "TITLE_AND_BODY"
                                }
                            }
                        }
                        for _ in extra
                    ]
                    updated = await http.post(
                        f"{base}/{quote(presentation_id)}:batchUpdate",
                        json={"requests": requests},
                    )
                    if updated.status_code != 200:
                        return _error(
                            "presentation created but adding slides failed "
                            f"({updated.status_code}): {redact_error(updated.text, 300)}"
                        )
                if wanted:
                    detail = await http.get(f"{base}/{quote(presentation_id)}")
                    if detail.status_code == 200:
                        slides = (detail.json() or {}).get("slides") or []
                        inserts: list[dict[str, Any]] = []
                        for index, spec in enumerate(wanted):
                            slide_index = index + 1
                            if slide_index >= len(slides):
                                break
                            for element in slides[slide_index].get("pageElements") or []:
                                placeholder = element.get("placeholder") or {}
                                kind = str(placeholder.get("type") or "")
                                object_id = element.get("objectId")
                                if not object_id:
                                    continue
                                title_slot = kind == "TITLE"
                                body_slot = kind == "BODY"
                                if title_slot and spec["title"]:
                                    inserts.append(
                                        {
                                            "insertText": {
                                                "objectId": object_id,
                                                "text": spec["title"],
                                            }
                                        }
                                    )
                                elif body_slot and spec["body"]:
                                    inserts.append(
                                        {
                                            "insertText": {
                                                "objectId": object_id,
                                                "text": spec["body"],
                                            }
                                        }
                                    )
                        if inserts:
                            filled = await http.post(
                                f"{base}/{quote(presentation_id)}:batchUpdate",
                                json={"requests": inserts},
                            )
                            if filled.status_code != 200:
                                return _error(
                                    "presentation created but writing slide text failed "
                                    f"({filled.status_code}): {redact_error(filled.text, 300)}"
                                )
            link = f"https://docs.google.com/presentation/d/{presentation_id}/edit"
            return (
                f"created Google Slides deck '{title}' with {max(1, len(wanted))} "
                f"slide(s) ({link})."
            )

        return _error(f"unknown google_slides action: {action}")

    async def _tool_google_api(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("use Google APIs")
        key = integrations.google_api_key(ctx.db, ctx.settings)
        if not key:
            return _error(
                "no Google API key configured. add one under `/nugget setup apis`."
            )
        action = str(args.get("action") or "").lower().strip()
        query = str(args.get("query") or "").strip()

        if action == "youtube_channel":
            if not query:
                return _error("query is required")
            async with httpx.AsyncClient(timeout=15) as http:
                search = await http.get(
                    "https://www.googleapis.com/youtube/v3/search",
                    params={
                        "part": "snippet",
                        "type": "channel",
                        "q": query,
                        "maxResults": "1",
                        "key": key,
                    },
                )
                if search.status_code != 200:
                    return _google_api_error("YouTube", search)
                items = (search.json() or {}).get("items") or []
                if not items:
                    return f"no YouTube channel matched {query!r}."
                first = items[0] or {}
                channel_id = str(
                    (first.get("id") or {}).get("channelId")
                    or (first.get("snippet") or {}).get("channelId")
                    or ""
                )
                if not channel_id:
                    return "YouTube returned no channel id."
                stats = await http.get(
                    "https://www.googleapis.com/youtube/v3/channels",
                    params={
                        "part": "snippet,statistics",
                        "id": channel_id,
                        "key": key,
                    },
                )
                latest = await http.get(
                    "https://www.googleapis.com/youtube/v3/search",
                    params={
                        "part": "snippet",
                        "channelId": channel_id,
                        "order": "date",
                        "type": "video",
                        "maxResults": "1",
                        "key": key,
                    },
                )
            if stats.status_code != 200:
                return _google_api_error("YouTube", stats)
            channel = ((stats.json() or {}).get("items") or [{}])[0] or {}
            snippet = channel.get("snippet") or {}
            statistics = channel.get("statistics") or {}
            payload: dict[str, Any] = {
                "channel_id": channel_id,
                "title": snippet.get("title"),
                "url": f"https://www.youtube.com/channel/{channel_id}",
                "subscribers": statistics.get("subscriberCount"),
                "views": statistics.get("viewCount"),
                "videos": statistics.get("videoCount"),
            }
            if latest.status_code == 200:
                videos = (latest.json() or {}).get("items") or []
                if videos:
                    video = videos[0] or {}
                    video_snippet = video.get("snippet") or {}
                    video_id = str((video.get("id") or {}).get("videoId") or "")
                    payload["latest_video"] = {
                        "title": video_snippet.get("title"),
                        "published": video_snippet.get("publishedAt"),
                        "url": f"https://youtu.be/{video_id}" if video_id else "",
                    }
            return _json(payload)

        if action == "travel_time":
            origin = str(args.get("origin") or "").strip()
            destination = str(args.get("destination") or "").strip()
            if not origin or not destination:
                return _error("origin and destination are required")
            mode = str(args.get("mode") or "driving").lower().strip()
            if mode not in {"driving", "walking", "bicycling", "transit"}:
                mode = "driving"
            async with httpx.AsyncClient(timeout=20) as http:
                resp = await http.get(
                    "https://maps.googleapis.com/maps/api/directions/json",
                    params={
                        "origin": origin,
                        "destination": destination,
                        "mode": mode,
                        "units": "metric",
                        "key": key,
                    },
                )
            try:
                data = resp.json() or {}
            except Exception:  # noqa: BLE001
                data = {}
            status = str(data.get("status") or "")
            if resp.status_code != 200 or status != "OK":
                detail = data.get("error_message") or redact_error(resp.text, 200)
                return _error(f"maps directions error ({status or resp.status_code}): {detail}")
            routes = data.get("routes") or []
            if not routes:
                return f"no route from {origin} to {destination} found."
            route = routes[0] or {}
            leg = ((route.get("legs") or [{}])[0]) or {}
            duration = (leg.get("duration") or {}).get("text") or "?"
            distance = (leg.get("distance") or {}).get("text") or "?"
            via = route.get("summary") or ""
            return (
                f"{origin} → {destination} by {mode}: {duration} ({distance})"
                + (f" via {via}" if via else "")
                + "."
            )

        if action == "places":
            if not query:
                return _error("query is required")
            async with httpx.AsyncClient(timeout=20) as http:
                resp = await http.get(
                    "https://maps.googleapis.com/maps/api/place/textsearch/json",
                    params={"query": query, "key": key},
                )
            try:
                data = resp.json() or {}
            except Exception:  # noqa: BLE001
                data = {}
            status = str(data.get("status") or "")
            if resp.status_code != 200 or status not in {"OK", "ZERO_RESULTS"}:
                detail = data.get("error_message") or redact_error(resp.text, 200)
                return _error(f"places error ({status or resp.status_code}): {detail}")
            results = data.get("results") or []
            if not results:
                return f"no places matched {query!r}."
            return _json(
                [
                    {
                        "name": place.get("name"),
                        "address": place.get("formatted_address"),
                        "rating": place.get("rating"),
                        "ratings": place.get("user_ratings_total"),
                        "place_id": place.get("place_id"),
                    }
                    for place in results[:5]
                ]
            )

        if action == "translate":
            text = str(args.get("text") or query).strip()
            if not text:
                return _error("text is required")
            target = str(args.get("to") or "en").strip() or "en"
            source = str(args.get("from") or "").strip()
            payload: dict[str, Any] = {
                "q": [text],
                "target": target,
                "format": "text",
            }
            if source:
                payload["source"] = source
            async with httpx.AsyncClient(timeout=20) as http:
                resp = await http.post(
                    "https://translation.googleapis.com/language/translate/v2",
                    params={"key": key},
                    json=payload,
                )
            if resp.status_code != 200:
                return _google_api_error("Google Translate", resp)
            translations = ((resp.json() or {}).get("data") or {}).get("translations") or []
            if not translations:
                return "google translate returned nothing."
            translated = html.unescape(str(translations[0].get("translatedText") or ""))
            return _json(
                {
                    "translated": translated,
                    "from": translations[0].get("detectedSourceLanguage") or source or "auto",
                    "to": target,
                }
            )

        if action == "books":
            if not query:
                return _error("query is required")
            async with httpx.AsyncClient(timeout=20) as http:
                resp = await http.get(
                    "https://www.googleapis.com/books/v1/volumes",
                    params={"q": query, "maxResults": "5", "key": key},
                )
            if resp.status_code != 200:
                return _google_api_error("Google Books", resp)
            items = (resp.json() or {}).get("items") or []
            if not items:
                return f"no books matched {query!r}."
            return _json(
                [
                    {
                        "title": (item.get("volumeInfo") or {}).get("title"),
                        "authors": (item.get("volumeInfo") or {}).get("authors"),
                        "published": (item.get("volumeInfo") or {}).get("publishedDate"),
                        "link": (item.get("volumeInfo") or {}).get("infoLink"),
                    }
                    for item in items[:5]
                ]
            )

        return _error(
            "unknown google_api action: use youtube_channel, travel_time, places, "
            "translate, or books"
        )

    async def _tool_google_search_console(
        self, args: dict[str, Any], ctx: ToolContext
    ) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Search Console")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        action = str(args.get("action") or "queries").lower().strip()
        headers = {"Authorization": f"Bearer {token}"}
        sites_url = "https://www.googleapis.com/webmasters/v3/sites"
        async with httpx.AsyncClient(timeout=20, headers=headers) as http:
            sites_resp = await http.get(sites_url)
        if sites_resp.status_code != 200:
            return _google_api_error("Google Search Console", sites_resp)
        sites = (sites_resp.json() or {}).get("siteEntry") or []
        if action == "sites":
            return _json(
                [
                    {
                        "site": entry.get("siteUrl"),
                        "permission": entry.get("permissionLevel"),
                    }
                    for entry in sites
                ]
            )
        site = str(args.get("site") or "").strip()
        if not site:
            if len(sites) == 1:
                site = str(sites[0].get("siteUrl") or "")
            elif sites:
                names = ", ".join(str(item.get("siteUrl")) for item in sites[:10])
                return _error(f"pick a site with the site argument: {names}")
            else:
                return _error(
                    "no Search Console sites are verified for this account. add one at "
                    "search.google.com/search-console first"
                )
        try:
            days = _int_arg(args, "days", 28, 1, 180)
        except (TypeError, ValueError):
            days = 28
        try:
            limit = _int_arg(args, "limit", 20, 1, 50)
        except (TypeError, ValueError):
            limit = 20
        dimension = "query" if action == "queries" else "page"
        payload = {
            "startDate": f"{days}daysAgo",
            "endDate": "today",
            "dimensions": [dimension],
            "rowLimit": limit,
        }
        async with httpx.AsyncClient(timeout=25, headers=headers) as http:
            resp = await http.post(
                f"{sites_url}/{quote(site, safe='')}/searchAnalytics/query",
                json=payload,
            )
        if resp.status_code != 200:
            return _google_api_error("Google Search Console", resp)
        rows = (resp.json() or {}).get("rows") or []
        if not rows:
            return f"no Search Console {dimension} data for {site} in the last {days} days."
        return _json(
            {
                "site": site,
                "days": days,
                "rows": [
                    {
                        dimension: (row.get("keys") or [""])[0],
                        "clicks": row.get("clicks"),
                        "impressions": row.get("impressions"),
                        "ctr_percent": round(float(row.get("ctr") or 0) * 100, 1),
                        "position": round(float(row.get("position") or 0), 1),
                    }
                    for row in rows
                ],
            }
        )

    async def _tool_google_analytics(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("access Google Analytics")
        token = await self._get_google_token(ctx)
        if not token:
            return _error("Google credentials not configured (use `/nugget setup google`)")
        property_id = (
            str(args.get("property_id") or "").strip().removeprefix("properties/")
        )
        if not property_id:
            return _error(
                "property_id is required: the GA4 property id, e.g. 123456789 "
                "(Admin → Property settings)"
            )
        action = str(args.get("action") or "traffic").lower().strip()
        try:
            days = _int_arg(args, "days", 7, 1, 90)
        except (TypeError, ValueError):
            days = 7
        try:
            limit = _int_arg(args, "limit", 10, 1, 50)
        except (TypeError, ValueError):
            limit = 10
        headers = {"Authorization": f"Bearer {token}"}
        base = f"https://analyticsdata.googleapis.com/v1beta/properties/{quote(property_id)}"
        if action == "realtime":
            endpoint = f"{base}:runRealtimeReport"
            payload = {
                "metrics": [{"name": "activeUsers"}],
                "dimensions": [{"name": "unifiedScreenName"}],
                "limit": limit,
            }
        else:
            endpoint = f"{base}:runReport"
            payload = {
                "dateRanges": [{"startDate": f"{days}daysAgo", "endDate": "today"}],
                "dimensions": [{"name": "pagePath"}],
                "metrics": [
                    {"name": "sessions"},
                    {"name": "totalUsers"},
                    {"name": "screenPageViews"},
                ],
                "limit": limit,
            }
        async with httpx.AsyncClient(timeout=25, headers=headers) as http:
            resp = await http.post(endpoint, json=payload)
        if resp.status_code != 200:
            return _google_api_error("Google Analytics", resp)
        data = resp.json() or {}
        rows = []
        for row in data.get("rows") or []:
            dimension = ((row.get("dimensionValues") or [{}])[0] or {}).get("value")
            metrics = [
                (value or {}).get("value")
                for value in row.get("metricValues") or []
            ]
            rows.append({"dimension": dimension, "metrics": metrics})
        return _json(
            {
                "property_id": property_id,
                "window_days": days if action != "realtime" else 0,
                "rows": rows,
            }
        )

    async def _tool_mac_control(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("control the Mac")
        if not ctx.is_dm:
            return _error("mac_control is only permitted in direct messages")
        mac = integrations.mac_config(ctx.db, ctx.settings)
        bridge_url = mac["url"]
        bridge_token = mac["token"]

        if bridge_url:
            parsed = urlparse(bridge_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                return _error("the Mac bridge URL must be a plain http(s) URL")
            if parsed.scheme != "https" and parsed.hostname not in {
                "localhost",
                "127.0.0.1",
                "::1",
            }:
                return _error("the Mac bridge URL must use https unless it is loopback")
            headers = {"Authorization": f"Bearer {bridge_token}"} if bridge_token else {}
            try:
                # stream so a misbehaving bridge cannot make the bot buffer
                # an unbounded response before the truncation below
                async with httpx.AsyncClient(timeout=20, headers=headers) as http, http.stream(
                    "POST", f"{bridge_url.rstrip('/')}/action", json=args
                ) as resp:
                        status = resp.status_code
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > 64_000:
                                break
                text = bytes(buf).decode("utf-8", errors="replace")
                if status != 200:
                    return _error(f"mac bridge error ({status}): {text[:300]}")
                return text[:4000]
            except Exception as exc:  # noqa: BLE001
                return _error(f"mac bridge request failed: {redact_error(str(exc), 160)}")

        if sys.platform != "darwin":
            return _error("Mac link unavailable: not running on macOS and MAC_BRIDGE_URL is not configured.")

        async def _run(*cmd: str, stdin_data: bytes | None = None, timeout: float = 15.0) -> tuple[int, str, str]:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=safe_env(),
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(stdin_data), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return -1, "", "command timed out"
            return (
                proc.returncode or 0,
                out_b.decode("utf-8", errors="replace").strip(),
                err_b.decode("utf-8", errors="replace").strip(),
            )

        action = str(args.get("action") or "status").lower().strip()
        if action == "status":
            _, batt, _ = await _run("pmset", "-g", "batt")
            _, vol, _ = await _run("osascript", "-e", "get volume settings")
            _, up, _ = await _run("uptime")
            return _json({"battery": batt, "volume": vol, "uptime": up})

        if action == "volume":
            level = args.get("level")
            if level is not None:
                try:
                    vol_int = max(0, min(100, int(level)))
                    code, _, err = await _run("osascript", "-e", f"set volume output volume {vol_int}")
                    return f"set Mac volume to {vol_int}%." if code == 0 else _error(err or "failed to set volume")
                except ValueError:
                    pass
            code, vol, err = await _run("osascript", "-e", "get volume settings")
            return vol if code == 0 else _error(err or "failed to get volume")

        if action == "frontmost":
            code, out, err = await _run(
                "osascript",
                "-e",
                'tell application "System Events" to get name of first process whose frontmost is true',
            )
            return out if code == 0 else _error(err or "failed to get frontmost app")

        if action == "apps":
            code, out, err = await _run(
                "osascript",
                "-e",
                'tell application "System Events" to get name of every process whose visible is true',
            )
            return out if code == 0 else _error(err or "failed to list apps")

        if action == "open":
            target = str(args.get("target") or "").strip()
            if not target:
                return _error("target is required for open")
            if target.startswith(("http://", "https://", "/", "~")) or "." in target:
                path_or_url = os.path.expanduser(target) if target.startswith("~") else target
                code, _, err = await _run("open", path_or_url)
            else:
                code, _, err = await _run("open", "-a", target)
                if code != 0:
                    code, _, err = await _run("open", target)
            return f"opened {target}." if code == 0 else _error(err or f"failed to open {target}")

        if action == "notify":
            text = str(args.get("text") or "").strip()
            title = str(args.get("title") or "Chicen Nugget").strip()
            if not text:
                return _error("text is required for notify")
            code, _, err = await _run(
                "osascript",
                "-e",
                "on run argv",
                "-e",
                "display notification (item 1 of argv) with title (item 2 of argv)",
                "-e",
                "end run",
                "--",
                text,
                title,
            )
            return "sent Mac notification." if code == 0 else _error(err or "notification failed")

        if action == "clipboard":
            if "text" in args and args["text"] is not None:
                code, _, err = await _run("pbcopy", stdin_data=str(args["text"]).encode("utf-8"))
                return "updated Mac clipboard." if code == 0 else _error(err or "pbcopy failed")
            code, out, err = await _run("pbpaste")
            return out[:4000] if code == 0 else _error(err or "pbpaste failed")

        if action == "applescript":
            script = str(args.get("script") or "").strip()
            if not script:
                return _error("script is required")
            code, out, err = await _run("osascript", "-e", script)
            return out[:4000] if code == 0 else _error(err or f"osascript exited with {code}")

        if action == "run":
            command = str(args.get("command") or "").strip()
            if not command:
                return _error("command is required")
            code, out, err = await _run("/bin/zsh", "-c", command)
            combined = "\n".join(x for x in (out, err) if x)
            return f"exit {code}:\n{combined[:4000]}" if combined else f"exit {code} (no output)"

        if action == "lock":
            code, _, err = await _run("pmset", "displaysleepnow")
            return "locked the Mac screen." if code == 0 else _error(err or "failed to lock the Mac")

        if action == "sleep":
            code, _, err = await _run("pmset", "sleepnow")
            return "put the Mac to sleep." if code == 0 else _error(err or "failed to sleep the Mac")

        if action == "say":
            text = str(args.get("text") or "").strip()
            if not text:
                return _error("text is required for say")
            code, _, err = await _run("say", text, timeout=30)
            return "spoke the text on the Mac." if code == 0 else _error(err or "say failed")

        return _error(f"unknown mac_control action: {action}")

    async def _tool_pending_access_requests(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can see access requests")
        rows = ctx.db.pending_access()
        if not rows:
            return "no pending access requests."
        return _json(
            [
                {
                    "id": row["id"],
                    "user": row["user_id"],
                    "reason": row["reason"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        )

    async def _tool_get_stats(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can see workspace stats")
        return format_stats(ctx.db.stats())

    async def _tool_fetch_url(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can fetch urls")
        url = str(args.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return _error("only public http(s) urls are allowed")
        if await self._is_private_host(parsed.hostname):
            return _error("that host resolves to a private address")

        try:
            offset = _int_arg(args, "offset", 0, 0, 100000)
        except (TypeError, ValueError):
            offset = 0
        find = str(args.get("find") or "").strip()

        text_result = None
        try:
            async with public_http(
                timeout=15,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            ) as http:
                # A page only needs enough text for the model. Stream it so a
                # hostile or accidental multi-gigabyte response cannot exhaust
                # the bot's memory.
                status, body, headers = await _download_capped(
                    http, url, 2_000_000
                )
            if status < 400 and body:
                content_type = headers.get("content-type", "")
                decoded = body.decode("utf-8", errors="replace")
                if "json" in content_type:
                    text_result = decoded[:FETCH_FULL_CAP]
                elif "html" in content_type or "text" in content_type:
                    parser = _TextExtractor()
                    parser.feed(decoded[:500_000])
                    extracted = html.unescape("".join(parser.parts))
                    cleaned = "\n".join(line.strip() for line in extracted.splitlines() if line.strip())
                    if len(cleaned) > 100:
                        text_result = cleaned[:FETCH_FULL_CAP]
        except Exception:
            logger.debug("direct fetch failed for %s, trying exa contents", url)

        if text_result:
            return window_page_text(text_result, offset, find)

        # Fallback to Hack Club AI Exa contents for JS-rendered or bot-blocked pages
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                response = await http.post(
                    f"{self.settings.ai_base_url}/exa/contents",
                    headers={"Authorization": f"Bearer {self.settings.ai_api_key}"},
                    json={"urls": [url], "text": {"maxCharacters": 60_000}},
                )
                if response.status_code == 200:
                    data = response.json()
                    for r in data.get("results") or []:
                        text = (r.get("text") or "").strip()
                        if text:
                            title = (r.get("title") or "").strip()
                            prefix = f"# {title}\n\n" if title else ""
                            return window_page_text(f"{prefix}{text}", offset, find)
        except Exception as exc:
            logger.debug("exa contents failed for %s: %s", url, exc)

        return _error(f"could not fetch or extract content from {url}")

    async def _tool_search_web(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can search the web")
        query = str(args.get("query") or "").strip()
        if not query:
            return _error("query is required")

        # 1. Primary: Hack Club AI Exa answer proxy
        try:
            async with httpx.AsyncClient(timeout=25) as http:
                response = await http.post(
                    f"{self.settings.ai_base_url}/exa/answer",
                    headers={"Authorization": f"Bearer {self.settings.ai_api_key}"},
                    json={"query": query},
                )
                if response.status_code == 200:
                    data = response.json()
                    answer = (data.get("answer") or "").strip()
                    if answer:
                        citations = [
                            c.get("url")
                            for c in (data.get("citations") or [])
                            if isinstance(c, dict) and c.get("url")
                        ]
                        if citations:
                            sources = "\n".join(f"- {u}" for u in citations[:5])
                            return f"{answer}\n\nsources:\n{sources}"
                        return answer
        except Exception:
            logger.exception("exa search failed, trying fallback")

        # 2. Tavily if key is configured
        if self.settings.tavily_api_key:
            try:
                async with httpx.AsyncClient(timeout=25) as http:
                    response = await http.post(
                        "https://api.tavily.com/search",
                        json={
                            "api_key": self.settings.tavily_api_key,
                            "query": query,
                            "search_depth": "basic",
                            "max_results": 5,
                            "include_answer": True,
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                return _json(
                    {
                        "answer": data.get("answer"),
                        "results": [
                            {"title": item.get("title"), "url": item.get("url"), "content": item.get("content", "")[:700]}
                            for item in (data.get("results") or [])
                        ],
                    }
                )
            except Exception:
                logger.exception("tavily search failed, trying fallback")

        # 3. Sonar on Hack Club AI
        try:
            async with httpx.AsyncClient(timeout=25) as http:
                response = await http.post(
                    f"{self.settings.ai_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.settings.ai_api_key}"},
                    json={
                        "model": "perplexity/sonar",
                        "messages": [
                            {
                                "role": "system",
                                "content": "You are a concise web search assistant. Provide accurate, up-to-date facts and sources.",
                            },
                            {"role": "user", "content": query},
                        ],
                        "max_tokens": 600,
                        "temperature": 0.2,
                    },
                )
                response.raise_for_status()
                data = response.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
                return _json({"query": query, "answer": content})
        except Exception as exc:  # noqa: BLE001
            return _error(f"web search failed: {redact_error(str(exc), 160)}")

    async def _tool_overlay_image(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can use overlay_image")
        base_ref = args.get("base")
        overlay_ref = args.get("overlay")
        if not isinstance(base_ref, str) or not base_ref.strip():
            return _error(
                "base is required: pass 'me' for your pfp, 'attached', a Slack "
                "file id/URL, or an image URL"
            )
        if not isinstance(overlay_ref, str) or not overlay_ref.strip():
            return _error(
                "overlay is required: pass ':santa:', a Unicode emoji, an image "
                "reference, or an SVG/PNG URL"
            )
        if not ctx.channel_id:
            return _error("no channel or dm context to post the image to")
        try:
            base_bytes, _base_mime = await self._resolve_reference_image(
                base_ref, ctx, field="base"
            )
        except ValueError as exc:
            return _error(str(exc))
        try:
            overlay_bytes, overlay_mime, overlay_label = (
                await self._resolve_overlay_source(overlay_ref, ctx)
            )
        except ValueError as exc:
            return _error(str(exc))
        if overlay_mime == "image/svg+xml":
            try:
                overlay_bytes = await image_overlay.rasterize_svg(overlay_bytes)
            except image_overlay.OverlayError as exc:
                return _error(str(exc))
        try:
            output, width, height = await asyncio.to_thread(
                image_overlay.composite_images,
                base_bytes,
                overlay_bytes,
                position=args.get("position") or "top",
                x_percent=args.get("x_percent"),
                y_percent=args.get("y_percent"),
                width_percent=args.get(
                    "width_percent", image_overlay.DEFAULT_WIDTH_PERCENT
                ),
                rotate_degrees=args.get("rotate_degrees", 0),
                opacity=args.get("opacity", 1),
                flip_horizontal=args.get("flip_horizontal", False),
            )
        except image_overlay.OverlayError as exc:
            return _error(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("local image overlay failed")
            return _error(
                f"couldn't overlay the image: {redact_error(str(exc), 160)}"
            )
        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=output,
                filename=f"nugget-overlay-{int(time.time())}.png",
                initial_comment=f":art: overlaid {escape_mrkdwn(overlay_label)}",
            )
            return (
                f"image successfully overlaid locally with {overlay_label} "
                f"(no image model used) and uploaded: {width}x{height} png. "
                "do not claim details you didn't verify."
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload image: {redact_error(str(exc), 160)}")

    async def _tool_generate_image(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not image_access.can_generate(ctx.settings, ctx.db, ctx.user_id):
            return _error("you are not on the image allowlist; ask an admin to add you")
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return _error("prompt is required")
        from bot.features.ai_commands import (
            MAX_IMAGE_REFERENCES,
            ImageError,
            ReferenceImageError,
            _generate_image,
            _image_error,
        )

        raw_refs = args.get("reference_images")
        if raw_refs is None:
            raw_refs = args.get("reference_image")
        if raw_refs is None:
            raw_refs = args.get("referenceImages")
        if raw_refs is None:
            raw_refs = []
        elif isinstance(raw_refs, str):
            raw_refs = [raw_refs]
        if not isinstance(raw_refs, list):
            return _error("reference_images must be a list of image references")
        if len(raw_refs) > MAX_IMAGE_REFERENCES:
            return _error(
                f"up to {MAX_IMAGE_REFERENCES} reference images can be edited at once"
            )
        if raw_refs and not _need_owner(ctx):
            return _error(
                "editing images with reference_images is only for the owner/admin"
            )
        gate = runtime.gate or Gate(ctx.settings, budget=getattr(runtime, "budget", None))
        verdict = await gate.review(prompt, user_id=ctx.user_id)
        if not verdict.allowed:
            if verdict.unavailable:
                return _error(IMAGE_CHECK_DOWN)
            return _error("i can't generate that one. image prompts have to stay sfw and respectful.")
        if runtime.budget is not None:
            if runtime.budget.exhausted():
                return _error("the daily ai budget is used up; images are paused until 00:00 UTC.")
            if runtime.budget.user_exhausted(ctx.user_id):
                return _error("you've hit your daily ai limit; images are paused until 00:00 UTC.")
        ratio = str(args.get("ratio") or "1:1").strip()
        if ratio not in {"1:1", "16:9", "9:16", "4:3", "3:4"}:
            ratio = "1:1"
        if not ctx.channel_id:
            return _error("no channel or dm context to post the image to")
        reference_images: list[tuple[bytes, str]] = []
        for ref in raw_refs:
            try:
                reference_images.append(
                    await self._resolve_reference_image(ref, ctx)
                )
            except (ValueError, ImageError) as exc:
                return _error(str(exc))
        try:
            image_bytes, mime = await _generate_image(
                prompt, ratio, reference_images or None
            )
        except ReferenceImageError as exc:
            return _error(str(exc))
        except ImageError as exc:
            return _error(_image_error(exc))
        except Exception as exc:  # noqa: BLE001
            return _error(f"image generation failed: {redact_error(str(exc), 160)}")
        cfg = images.imagine_config(ctx.settings, ctx.db)
        if runtime.budget is not None:
            runtime.budget.record(
                kind="image",
                model=cfg.model or "image",
                user_id=ctx.user_id,
                cost_usd=cfg.cost_usd,
            )
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif"}.get(
            mime, "png"
        )
        action = "edited" if reference_images else "generated"
        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=image_bytes,
                filename=f"nugget-{int(time.time())}.{ext}",
                initial_comment=f":art: {action}: *{disarm_broadcasts(escape_mrkdwn(prompt))}*",
            )
            return f"image successfully {action} and uploaded to conversation for: {prompt}"
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload image: {redact_error(str(exc), 160)}")

    async def _tool_speak(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can make voice clips")
        settings = ctx.settings
        cfg = tts.voice_config(settings, ctx.db)
        if not settings.ai_api_key or not cfg.model:
            return _error("voice is not configured; set TTS_MODEL and AI_API_KEY")
        text = str(args.get("text") or "").strip()
        if not text:
            return _error("text is required")
        if not ctx.channel_id:
            return _error("no channel or dm context to post the voice clip to")

        clipped = tts.clip_text(text, cfg.max_chars)
        voice = str(args.get("voice") or "").strip() or None
        language = str(args.get("language") or "").strip() or None
        style = str(args.get("style") or "").strip() or None
        from bot.features.ai_commands import _tts_error

        try:
            audio, _, extension = await tts.synthesize(
                clipped,
                settings,
                voice=voice,
                language=language,
                style=style,
                db=ctx.db,
            )
        except tts.TTSError as exc:
            return _error(_tts_error(exc))
        except Exception as exc:  # noqa: BLE001
            return _error(f"voice generation failed: {redact_error(str(exc), 160)}")

        if runtime.budget is not None:
            runtime.budget.record(
                kind="tts",
                model=cfg.model,
                user_id=ctx.user_id,
                cost_usd=len(clipped) / 1000 * cfg.cost_per_1k_chars,
            )

        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=audio,
                filename=f"nugget-{int(time.time())}.{extension}",
                title="voice clip",
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload voice clip: {redact_error(str(exc), 160)}")
        return f"voice clip uploaded ({len(clipped)} characters spoken)"

    async def _tool_make_chart(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can render charts")
        if not ctx.channel_id:
            return _error("no channel or dm context to post the chart to")
        kind = str(args.get("type") or "bar").strip().lower()
        if kind not in {"bar", "line", "pie", "scatter", "hist"}:
            return _error("type must be bar, line, pie, scatter or hist")
        title = str(args.get("title") or "").strip()[:160]
        labels = [str(item)[:60] for item in (args.get("labels") or [])]
        values = _numbers(args.get("values"))
        series = [
            (str(item.get("name") or f"series {i + 1}")[:60], _numbers(item.get("values")))
            for i, item in enumerate(args.get("series") or [])
            if isinstance(item, dict)
        ]
        if not series and values:
            series = [("", values)]
        if not series:
            return _error("values or series is required")
        if len(series) == 1 and labels and len(labels) != len(series[0][1]):
            return _error("labels and values must be the same length")

        try:
            import matplotlib

            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            fig, ax = plt.subplots(figsize=(8, 4.5), dpi=160)
            fig.patch.set_facecolor("#ffffff")
            ax.set_facecolor("#ffffff")
            ax.grid(True, axis="y", alpha=0.25, linewidth=0.8)
            ax.spines[["top", "right"]].set_visible(False)

            if kind == "pie":
                name, data = series[0]
                if len(labels) != len(data):
                    return _error("pie charts need one label per value")
                ax.pie(data, labels=labels, autopct="%1.0f%%", startangle=90)
                ax.axis("equal")
            elif kind == "hist":
                for name, data in series:
                    if data:
                        ax.hist(data, bins=min(20, max(4, len(data) // 2)), label=name or None, alpha=0.75)
            elif kind == "scatter":
                x = labels or [str(i + 1) for i in range(len(series[0][1]))]
                for name, data in series:
                    ax.scatter(x[: len(data)], data, label=name or None)
            else:
                x = labels or [str(i + 1) for i in range(max(len(s) for _, s in series))]
                for name, data in series:
                    if kind == "line":
                        ax.plot(x[: len(data)], data, marker="o", linewidth=2, label=name or None)
                    else:
                        ax.bar(x[: len(data)], data, label=name or None)
                if len(series) > 1:
                    ax.legend(frameon=False)
                ax.tick_params(axis="x", labelrotation=30)

            if kind != "pie":
                if title:
                    ax.set_title(title, loc="left", fontsize=13, fontweight="bold")
                if args.get("x_label"):
                    ax.set_xlabel(str(args["x_label"])[:80])
                if args.get("y_label"):
                    ax.set_ylabel(str(args["y_label"])[:80])
            elif title:
                ax.set_title(title, loc="left", fontsize=13, fontweight="bold")

            fig.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format="png")
            plt.close(fig)
        except Exception as exc:  # noqa: BLE001
            return _error(f"chart rendering failed: {redact_error(str(exc), 160)}")

        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=buf.getvalue(),
                filename=f"chart-{int(time.time())}.png",
                initial_comment=f":bar_chart: {escape_mrkdwn(title)}" if title else ":bar_chart: chart",
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload chart: {redact_error(str(exc), 160)}")
        return f"chart uploaded ({kind})" + (f": {title}" if title else "")

    async def _tool_make_deck(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can build decks")
        if not ctx.channel_id:
            return _error("no channel or dm context to post the deck to")
        title = str(args.get("title") or "").strip()[:140]
        if not title:
            return _error("title is required")
        subtitle = str(args.get("subtitle") or "").strip()[:180]
        raw_slides = [item for item in (args.get("slides") or []) if isinstance(item, dict)]
        if not raw_slides:
            return _error("at least one slide is required")
        if len(raw_slides) > 30:
            return _error("that is more than 30 slides; split it into two decks")

        try:
            from pptx import Presentation
            from pptx.util import Pt

            prs = Presentation()
            cover = prs.slides.add_slide(prs.slide_layouts[0])
            cover.shapes.title.text = title
            if subtitle and len(cover.placeholders) > 1:
                cover.placeholders[1].text = subtitle

            for item in raw_slides:
                slide = prs.slides.add_slide(prs.slide_layouts[1])
                slide.shapes.title.text = str(item.get("title") or "untitled")[:140]
                bullets = [str(b)[:400] for b in (item.get("bullets") or [])][:12]
                body = slide.placeholders[1].text_frame
                body.clear()
                for i, bullet in enumerate(bullets):
                    paragraph = body.paragraphs[0] if i == 0 else body.add_paragraph()
                    paragraph.text = bullet
                    paragraph.level = 0
                    paragraph.font.size = Pt(20)
                notes = str(item.get("notes") or "").strip()
                if notes:
                    slide.notes_slide.notes_text_frame.text = notes[:4000]

            buf = io.BytesIO()
            prs.save(buf)
        except Exception as exc:  # noqa: BLE001
            return _error(f"deck build failed: {redact_error(str(exc), 160)}")

        try:
            await ctx.client.files_upload_v2(
                channel=ctx.channel_id,
                thread_ts=ctx.thread_ts,
                file=buf.getvalue(),
                filename=f"deck-{int(time.time())}.pptx",
                initial_comment=f":bar_chart: {escape_mrkdwn(title)} ({len(raw_slides) + 1} slides)",
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to upload deck: {redact_error(str(exc), 160)}")
        return f"deck uploaded: {title} ({len(raw_slides) + 1} slides)"

    async def _tool_add_emoji(self, args: dict[str, Any], ctx: ToolContext) -> str:
        action = str(args.get("action") or "add").strip().lower()
        db = ctx.db
        if action in {"enable", "disable"}:
            if not _need_owner(ctx):
                return _error("only the owner/admin can turn emoji uploads on or off")
            db.kv_set(emoji_upload.ENABLED_KEY, "on" if action == "enable" else "off")
            return f"emoji uploads are now {'on' if action == 'enable' else 'off'}."
        if action == "set_log_channel":
            if not _need_owner(ctx):
                return _error("only the owner/admin can set the emoji log channel")
            raw = str(args.get("channel") or "").strip()
            if not raw:
                return _error("pass a channel id like C0123456789, or 'none' to clear it")
            match = re.search(r"\b([CG][A-Z0-9]{6,})\b", raw)
            if raw.lower() in {"none", "off", "clear"}:
                db.kv_set(emoji_upload.LOG_CHANNEL_KEY, "")
                return "emoji uploads are still logged in the database, but no longer posted to a channel."
            if not match:
                return _error("pass a channel id like C0123456789, or 'none'")
            client = ctx.bot_client or ctx.client
            try:
                info = await client.conversations_info(channel=match.group(1))
                channel_info = (info.get("channel") or {}) if info else {}
            except Exception as exc:  # noqa: BLE001
                return _error(f"couldn't open that channel: {error_code(exc) or exc}")
            if channel_info.get("is_archived"):
                return _error("that channel is archived")
            if not channel_info.get("is_member"):
                return _error("add the bot to that channel first, then set it as the log channel")
            db.kv_set(emoji_upload.LOG_CHANNEL_KEY, match.group(1))
            return f"emoji uploads will be logged in <#{match.group(1)}>."
        if action == "log":
            name = ""
            if args.get("name"):
                try:
                    name = emoji_upload.normalize_name(str(args.get("name")))
                except emoji_upload.EmojiUploadError as exc:
                    return _error(str(exc))
            user = str(args.get("user") or "").strip().strip("<@>")
            if _need_owner(ctx):
                # Successful adds first, so failed retries of a name can't push
                # the row that says who added it out of the limit.
                rows = db.emoji_uploads(name=name, user_id=user, limit=20, status="added")
                rows += db.emoji_uploads(name=name, user_id=user, limit=20, not_status="added")
                rows.sort(key=lambda row: row.get("id") or 0, reverse=True)
                rows = rows[:20] if not name else rows
                lines = [f"{row['created_at']} {emoji_upload.log_line(row)}" for row in rows]
            else:
                # Everyone else sees only emoji that really exist and who made
                # them, never failed attempts or the conversations they came from.
                rows = db.emoji_uploads(name=name, user_id=user, limit=20, status="added")
                lines = [
                    f"{row['created_at']} `:{inline_code(str(row.get('name') or '?'))}:` added by "
                    + (f"<@{row['user_id']}>" if row.get("user_id") else "someone")
                    for row in rows
                ]
            if not rows:
                return "no emoji uploads logged yet" + (f" for `:{inline_code(str(name))}:`" if name else "") + "."
            return "recent emoji uploads, newest first:\n" + "\n".join(lines)
        if action != "add":
            return _error(f"unknown action: {action}")

        if not emoji_upload.enabled(db):
            return _error("emoji uploads are turned off right now")
        credentials = emoji_upload.session_credentials(ctx.settings)
        if credentials is None:
            return _error("boi has no browser session login set up, so it can't add emoji")
        try:
            name = emoji_upload.normalize_name(str(args.get("name") or ""))
        except emoji_upload.EmojiUploadError as exc:
            return _error(str(exc))

        source = ""
        try:
            image_url = str(args.get("image_url") or "").strip()
            stack_refs = args.get("stack")
            if isinstance(stack_refs, list) and stack_refs:
                parts: list[bytes] = []
                labels: list[str] = []
                for ref in stack_refs[: image_overlay.MAX_STACK_IMAGES + 1]:
                    try:
                        content, mime, label = await self._resolve_overlay_source(
                            str(ref), ctx
                        )
                    except ValueError as exc:
                        raise emoji_upload.EmojiUploadError(str(exc)) from exc
                    if mime == "image/svg+xml":
                        try:
                            content = await image_overlay.rasterize_svg(content)
                        except image_overlay.OverlayError as exc:
                            raise emoji_upload.EmojiUploadError(str(exc)) from exc
                    parts.append(content)
                    labels.append(label)
                try:
                    stacked, _w, _h = await asyncio.to_thread(
                        image_overlay.stack_images,
                        parts,
                        direction=str(args.get("direction") or "vertical"),
                    )
                except image_overlay.OverlayError as exc:
                    raise emoji_upload.EmojiUploadError(str(exc)) from exc
                source = "stacked " + "+".join(labels[:8])
                prepared = await asyncio.to_thread(emoji_upload.prepare_image, stacked)
            elif image_url:
                source = emoji_upload.source_label(image_url)
                raw = await emoji_upload.download_url(image_url)
                prepared = await asyncio.to_thread(emoji_upload.prepare_image, raw)
            else:
                clients = [c for c in (ctx.client, ctx.bot_client, ctx.user_client) if c is not None]
                files = await emoji_upload.find_source_files(
                    clients, ctx.channel_id, ctx.message_ts, ctx.thread_ts
                )
                if not files:
                    return _error(
                        "attach an image (png, jpg or gif) to the message, reply to one in its "
                        "thread, or pass an image link"
                    )
                # Take the first attachment that downloads and decodes.
                last_error: emoji_upload.EmojiUploadError | None = None
                prepared = None
                for file in files:
                    source = str(file.get("id") or file.get("name") or "slack file")
                    try:
                        raw = await emoji_upload.download_slack_file(
                            file, str(ctx.settings.slack_bot_token or ""), credentials.cookie
                        )
                        prepared = await asyncio.to_thread(emoji_upload.prepare_image, raw)
                        break
                    except emoji_upload.EmojiUploadError as exc:
                        last_error = exc
                if prepared is None:
                    raise last_error or emoji_upload.EmojiUploadError(
                        "couldn't use any of the attached images."
                    )
        except emoji_upload.EmojiUploadError as exc:
            return await self._record_emoji_attempt(
                ctx, name=name, source=source, status="failed", error=str(exc)
            )

        # Write who asked before Slack changes, so an emoji can never exist
        # without its requester on record.
        row_id = ctx.db.add_emoji_upload(
            name=name,
            user_id=ctx.user_id,
            channel_id=ctx.channel_id or "",
            message_ts=ctx.message_ts or "",
            source=source,
            animated=prepared.animated,
            size_bytes=len(prepared.data),
            status="pending",
        )
        try:
            api_base = await emoji_upload.workspace_api_base(
                ctx.user_client or runtime.user_client
            )
            await emoji_upload.add_emoji(
                name,
                prepared,
                credentials,
                api_base,
                still_allowed=lambda: emoji_upload.enabled(ctx.db),
            )
        except emoji_upload.EmojiUploadError as exc:
            status = "unknown" if exc.uncertain else "failed"
            return await self._record_emoji_attempt(
                ctx, name=name, source=source, status=status, error=str(exc), row_id=row_id
            )

        try:
            ctx.db.update_emoji_upload(row_id, status="added")
        except Exception:  # noqa: BLE001 - the pending row still names the requester
            logger.exception("couldn't mark emoji upload %s as added", row_id)
        await self._post_emoji_log(
            ctx,
            {
                "name": name,
                "user_id": ctx.user_id,
                "channel_id": ctx.channel_id or "",
                "animated": prepared.animated,
                "status": "added",
            },
        )
        if ctx.channel_id and ctx.message_ts:
            with contextlib.suppress(Exception):
                await react(ctx.client, ctx.channel_id, ctx.message_ts, "white_check_mark")
        kind = "animated emoji" if prepared.animated else "emoji"
        return (
            f"added the {kind} :{name}: ({prepared.width}x{prepared.height}, "
            f"{len(prepared.data) // 1024}KB) to the workspace as boi, logged as added by "
            f"<@{ctx.user_id}>. reply with one short line that uses :{name}:."
        )

    async def _record_emoji_attempt(
        self,
        ctx: ToolContext,
        *,
        name: str,
        source: str,
        status: str,
        error: str,
        row_id: int | None = None,
    ) -> str:
        try:
            if row_id:
                ctx.db.update_emoji_upload(row_id, status=status, error=error)
            else:
                ctx.db.add_emoji_upload(
                    name=name,
                    user_id=ctx.user_id,
                    channel_id=ctx.channel_id or "",
                    message_ts=ctx.message_ts or "",
                    source=source,
                    status=status,
                    error=error,
                )
        except Exception:  # noqa: BLE001
            logger.exception("couldn't record the emoji upload attempt")
        await self._post_emoji_log(
            ctx,
            {
                "name": name,
                "user_id": ctx.user_id,
                "channel_id": ctx.channel_id or "",
                "status": status,
                "error": error,
            },
        )
        return _error(error)

    async def _post_emoji_log(self, ctx: ToolContext, row: dict[str, Any]) -> None:
        channel = emoji_upload.log_channel(ctx.db)
        client = ctx.bot_client or ctx.client
        if not channel or client is None:
            return
        try:
            await post(client, channel, emoji_upload.log_line(row))
        except Exception as exc:  # noqa: BLE001
            logger.warning("couldn't post the emoji log line: %s", exc)

    async def _tool_export_emoji(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not ctx.channel_id:
            return _error("no channel or dm context to send the emoji export to")
        raw_name = str(args.get("name") or "").strip()
        if raw_name.lower().strip(": ") in {
            "this",
            "that",
            "it",
            "these",
            "those",
            "one",
            "the emoji",
            "emoji",
        }:
            raw_name = ""
        candidates = [raw_name] if raw_name else emoji_export.emoji_targets_in_text(
            ctx.trigger_text
        )
        if not candidates:
            # "export this" often points at the message above or the thread
            # context, so prefer the latest emoji mentioned there.
            candidates = list(
                reversed(emoji_export.emoji_targets_in_text(ctx.context_text))
            )
        if not candidates:
            return _error(
                "pass an emoji name like `:peak:`, or reply to a message that has a "
                "custom or standard emoji in it"
            )

        clients = [ctx.client, ctx.bot_client, ctx.user_client]
        try:
            size = _int_arg(args, "size", emoji_export.DEFAULT_EXPORT_SIZE, 1, 100000)
        except (TypeError, ValueError):
            size = emoji_export.DEFAULT_EXPORT_SIZE
        artifact = None
        last_error: emoji_export.EmojiExportError | None = None
        for candidate in candidates[:5]:
            try:
                artifact = await emoji_export.export_emoji(
                    candidate,
                    clients,
                    size=size,
                    background=str(args.get("background") or "").strip() or None,
                    team_id=runtime.team_id,
                )
                break
            except emoji_export.EmojiExportError as exc:
                last_error = exc
        if artifact is None:
            return _error(str(last_error or "couldn't find that emoji"))

        is_dm = ctx.is_dm or ctx.channel_id.startswith("D")
        try:
            result = await emoji_export.deliver_export(
                ctx.client,
                artifact,
                channel=ctx.channel_id,
                user_id=ctx.user_id,
                is_dm=is_dm,
                thread_ts=ctx.thread_ts,
                message_ts=ctx.message_ts,
                reaction_client=ctx.client,
            )
        except emoji_export.EmojiExportError as exc:
            return _error(str(exc))
        except Exception as exc:
            logger.exception("emoji export delivery failed")
            return _error(f"couldn't send the emoji export: {redact_error(str(exc), 160)}")

        where = (
            "this dm"
            if result.mode == "dm" and not result.fallback_dm
            else "their dms"
            if result.mode == "dm"
            else "an ephemeral message only they can see"
        )
        if result.mode == "ephemeral" and result.dm_copy:
            where += ", with a copy saved in their dms"
        delivered = "the image is already delivered"
        if result.mode != "dm" or result.fallback_dm:
            delivered = "the image and checkmark are already delivered"
        animated = " (first frame of an animated emoji)" if artifact.animated else ""
        return (
            f"exported :{artifact.name}: as a {artifact.width}x{artifact.height} png "
            f"in {where}{animated}. {delivered}; do not post a public confirmation "
            "or the image again. output exactly [NO_REPLY] unless they asked a "
            "separate question."
        )

    async def _tool_flaron(self, args: dict[str, Any], ctx: ToolContext) -> str:
        action = str(args.get("action") or "").lower().strip()
        item_id = str(args.get("id") or "").strip()
        name = str(args.get("name") or "").strip()
        query = str(args.get("query") or "").strip()

        path_map = {
            "user": f"/user/{quote(item_id)}" if item_id else None,
            "channel": f"/channel/{quote(item_id)}" if item_id else None,
            "user_search": f"/users/search?{urlencode({'q': query})}" if query else None,
            "channel_search": f"/channels/search?{urlencode({'q': query})}" if query else None,
            "channel_by_name": f"/cname/{quote(name)}" if name else None,
            "channel_managers": f"/cman/{quote(item_id)}" if item_id else None,
            "channel_members": f"/ccount/{quote(item_id)}" if item_id else None,
            "app": f"/app/{quote(item_id)}" if item_id else None,
            "emoji": f"/emoji/{quote(name)}" if name else None,
            "command": f"/command/{quote(name)}" if name else None,
            "promote": f"/promote/{quote(item_id)}" if item_id else None,
        }
        path = path_map.get(action)
        if not path:
            return _error(f"invalid action {action!r} or missing required id/name/query parameter")

        url = f"https://flaron.halceon.dev{path}"
        try:
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get(url)
                if resp.status_code == 404:
                    return f"no flaron data found for {action} ({item_id or name or query})"
                resp.raise_for_status()
                return _json(resp.json())
        except Exception as exc:  # noqa: BLE001
            return _error(f"flaron lookup failed: {redact_error(str(exc), 160)}")

    async def _tool_fetch_slack_message(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("fetch slack messages")
        ref = str(args.get("ref") or "").strip()
        if not ref:
            return _error("ref is required")
        cid, ts = parse_slack_ref(ref)
        if not cid:
            return _error("could not parse a slack channel or link from reference")
        if not ts:
            return _error(f"found channel <#{cid}> but no specific message timestamp")
        client = ctx.client
        if cid.startswith("D") and ctx.user_client and client is not ctx.user_client:
            client = ctx.user_client
        try:
            resp = await client.conversations_history(channel=cid, latest=ts, inclusive=True, limit=1)
            msgs = (resp.get("messages") or []) if resp.get("ok") else []
            if not msgs:
                resp2 = await client.conversations_replies(channel=cid, ts=ts, limit=1)
                msgs = (resp2.get("messages") or []) if resp2.get("ok") else []
        except Exception as exc:  # noqa: BLE001
            alt = ctx.user_client if client is not ctx.user_client else (ctx.bot_client or ctx.client)
            if alt and alt is not client:
                try:
                    resp = await alt.conversations_history(channel=cid, latest=ts, inclusive=True, limit=1)
                    msgs = (resp.get("messages") or []) if resp.get("ok") else []
                    if not msgs:
                        resp2 = await alt.conversations_replies(channel=cid, ts=ts, limit=1)
                        msgs = (resp2.get("messages") or []) if resp2.get("ok") else []
                except Exception as inner_exc:  # noqa: BLE001
                    return _error(f"failed to fetch slack message: {inner_exc}")
            else:
                return _error(f"failed to fetch slack message: {redact_error(str(exc), 160)}")
        if not msgs:
            return f"no message found in <#{cid}> at {ts}"
        msg = msgs[0]
        user = msg.get("user") or msg.get("bot_id") or "unknown"
        text = (msg.get("text") or "").strip()
        return f"message in <#{cid}> from <@{user}> at {ts}:\n{text}"

    async def _tool_summarize_thread(self, args: dict[str, Any], ctx: ToolContext) -> str:
        ref = str(args.get("ref") or "").strip()
        if ref:
            cid, ts = parse_slack_thread_ref(ref)
        elif ctx.channel_id and ctx.thread_ts:
            cid, ts = ctx.channel_id, ctx.thread_ts
        else:
            return _error("no thread specified and not currently inside a thread")
        if not cid or not ts:
            return _error("could not parse channel and thread timestamp")
        private = _need_private(ctx)
        if not private and cid != ctx.channel_id:
            # A guest may summarize the conversation they are already in, not
            # an arbitrary link that the owner's bot/user token can read.
            return _error(
                "only the owner/admin can summarize another channel's thread"
            )
        allowed = False
        policy = getattr(ctx.settings, "thread_summary_allowed", None)
        if callable(policy):
            try:
                allowed = policy(cid) is True
            except Exception:  # noqa: BLE001 - a broken policy must fail closed
                allowed = False
        if not private and not allowed:
            return _error(
                "only the owner/admin can summarize this thread. add the channel to "
                "`AI_THREAD_SUMMARY_CHANNELS` to let members ask for a tldr."
            )
        # A guest turn must never fall back to the owner's personal user token.
        client = self._thread_client(ctx, cid) if private else (ctx.bot_client or ctx.client)
        try:
            limit = (
                int(args["limit"])
                if args.get("limit") is not None
                else int(ctx.settings.thread_summary_max_messages)
            )
        except (KeyError, TypeError, ValueError):
            limit = int(ctx.settings.thread_summary_max_messages)
        limit = max(50, min(5000, limit))
        focus = str(args.get("focus") or "").strip()[:300]
        question = str(args.get("question") or "").strip()[:500]
        deep = bool(args.get("deep", False))
        try:
            digest = await summarize_thread(
                client,
                cid,
                ts,
                focus=focus,
                question=question,
                deep=deep,
                max_messages=limit,
                user_id=ctx.user_id,
            )
        except ValueError as exc:
            return _error(str(exc))
        except Exception as exc:  # noqa: BLE001
            from slack_sdk.errors import SlackApiError

            if not isinstance(exc, SlackApiError):
                # The read worked and the model step failed: another client
                # would only repeat the same model calls.
                # Provider errors can name internal endpoints; keep them in
                # the log, not in a result the model may repeat in a channel.
                logger.warning(
                    "thread summary model step failed: %s", str(exc)[:160]
                )
                return _error("could not summarize the thread: the model step failed")
            if private:
                alt = (
                    ctx.user_client
                    if client is not ctx.user_client
                    else (ctx.bot_client or ctx.client)
                )
            else:
                alt = ctx.bot_client or ctx.client
            if not alt or alt is client:
                return _error(f"failed to read thread: {redact_error(str(exc), 160)}")
            try:
                digest = await summarize_thread(
                    alt,
                    cid,
                    ts,
                    focus=focus,
                    question=question,
                    deep=deep,
                    max_messages=limit,
                    user_id=ctx.user_id,
                )
            except Exception as inner_exc:  # noqa: BLE001
                return _error(f"failed to read thread: {inner_exc}")
        if not digest.messages:
            return "thread has no messages or could not be read"
        return format_digest(digest)

    def _thread_client(self, ctx: ToolContext, channel: str):
        """DMs need the user session; the bot token can't read them."""
        if channel.startswith("D") and ctx.user_client and ctx.client is not ctx.user_client:
            return ctx.user_client
        return ctx.client

    async def _tool_thread_permalink(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can fetch permalinks")
        ref = str(args.get("ref") or "").strip()
        if ref:
            cid, ts = parse_slack_thread_ref(ref)
        elif ctx.channel_id and ctx.thread_ts:
            cid, ts = ctx.channel_id, ctx.thread_ts
        else:
            return _error("no thread specified and not currently inside a thread")
        if not cid or not ts:
            return _error("could not parse channel and thread timestamp")
        link = await thread_permalink(self._thread_client(ctx, cid), cid, ts)
        if not link:
            return _error("slack did not return a permalink; is the bot in that channel?")
        return _json({"permalink": link, "channel": cid, "thread_ts": ts})

    async def _tool_ocr_document(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can use OCR")
        url = str(args.get("url") or "").strip()
        if not url:
            return _error("url is required")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return _error("only public http(s) urls are allowed")
        if await self._is_private_host(parsed.hostname):
            return _error("that host resolves to a private address")
        doc_type = "document_url" if parsed.path.lower().endswith(".pdf") else "image_url"
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                response = await http.post(
                    f"{self.settings.ai_base_url}/ocr",
                    headers={"Authorization": f"Bearer {self.settings.ai_api_key}"},
                    json={
                        "model": "mistral-ocr-latest",
                        "document": {"type": doc_type, doc_type: url},
                    },
                )
                if response.status_code != 200:
                    return _error(f"ocr failed with http {response.status_code}: {redact_error(response.text, 200)}")
                data = response.json()
                pages = [
                    (p.get("markdown") or "").strip()
                    for p in (data.get("pages") or [])
                    if isinstance(p, dict)
                ]
                text = "\n\n--- page ---\n\n".join(p for p in pages if p)
                if not text:
                    return "ocr returned no readable text"
                return text[:MAX_TOOL_RESULT]
        except Exception as exc:  # noqa: BLE001
            return _error(f"ocr failed: {redact_error(str(exc), 160)}")

    async def _tool_public_holidays(self, args: dict[str, Any], ctx: ToolContext) -> str:
        country = str(args.get("country") or "US").strip().upper()
        if not re.match(r"^[A-Z]{2}$", country):
            country = "US"
        year = args.get("year")
        if year:
            try:
                year_int = int(year)
                api_url = f"https://date.nager.at/api/v3/PublicHolidays/{year_int}/{country}"
            except (ValueError, TypeError):
                api_url = f"https://date.nager.at/api/v3/NextPublicHolidays/{country}"
        else:
            api_url = f"https://date.nager.at/api/v3/NextPublicHolidays/{country}"
        try:
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get(api_url)
                if resp.status_code == 404:
                    return f"no holiday data found for country code {country}"
                resp.raise_for_status()
                data = resp.json()
            if not isinstance(data, list) or not data:
                return f"no public holidays found for {country}"
            lines = [f"public holidays for {country}:"]
            for h in data[:15]:
                date_str = h.get("date")
                name = h.get("name")
                local_name = h.get("localName")
                label = f"{name} ({local_name})" if local_name and local_name != name else name
                lines.append(f"- {date_str}: {label}")
            return "\n".join(lines)
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to fetch holidays: {redact_error(str(exc), 160)}")

    async def _tool_check_emails(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("check emails")
        imap = integrations.imap_config(ctx.db, ctx.settings)
        host = imap["host"]
        user = imap["user"]
        password = imap["password"]
        try:
            port = int(imap["port"] or 993)
        except ValueError:
            port = 993
        if not host or not user or not password:
            return (
                "email credentials not configured. run `/nugget setup email` or ask me to open the setup panel."
            )
        action = str(args.get("action") or "unread").lower().strip()
        query = str(args.get("query") or "").strip()
        email_id = str(args.get("email_id") or "").strip()
        folder = str(args.get("folder") or "INBOX").strip()
        limit = _int_arg(args, "limit", 5, 1, 20)
        return await asyncio.to_thread(
            _sync_imap_op, host, port, user, password, folder, action, query, email_id, limit
        )

    async def _tool_hackatime_stats(self, args: dict[str, Any], ctx: ToolContext) -> str:
        username = str(args.get("username") or "").strip()
        if not username and _need_private(ctx):
            username = str(
                (ctx.db.kv_get("config:github_username") if ctx.db else "")
                or ctx.settings.github_username
                or ""
            ).strip()
        if not username:
            return _error("username is required")
        url = f"https://hackatime.hackclub.com/api/v1/users/{quote(username, safe='')}/stats"
        try:
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get(url)
                if resp.status_code == 404:
                    return f"no hackatime profile found for {username}"
                resp.raise_for_status()
                data = resp.json().get("data") or {}
            out = {
                "username": data.get("username") or username,
                "total_time": data.get("human_readable_total"),
                "daily_average": data.get("human_readable_daily_average"),
                "streak": data.get("streak"),
                "languages": [f"{l['name']}: {l.get('text', '')}" for l in (data.get("languages") or [])[:5]],
            }
            return _json(out)
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to fetch hackatime stats: {redact_error(str(exc), 160)}")

    async def _tool_github_info(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            # The configured token can read private repos and notifications, so
            # this must never be callable by a guest in a shared channel.
            return _private_denied("inspect github")
        action = str(args.get("action") or "repo").lower().strip()
        github = integrations.github_config(ctx.db, ctx.settings)
        target = str(args.get("target") or _default_repo(ctx.settings, ctx.db)).strip()
        if action == "user" and not target:
            target = github["username"]
        state = str(args.get("state") or "open").lower().strip()
        if state not in {"open", "closed", "all"}:
            state = "open"
        headers = {"User-Agent": "chicen-nugget-bot", "Accept": "application/vnd.github+json"}
        token = github["token"]
        if token:
            headers["Authorization"] = f"Bearer {token}"

        if action == "notifications":
            if not token:
                return _error("github notifications need a token. connect one with `/nugget setup github`")
            try:
                async with httpx.AsyncClient(timeout=12, headers=headers, follow_redirects=True) as http:
                    resp = await http.get(
                        "https://api.github.com/notifications",
                        params={"all": "false", "per_page": 10},
                    )
                if resp.status_code == 401:
                    return _error("github rejected the stored token. reconnect it with `/nugget setup github`")
                resp.raise_for_status()
                items = [
                    {
                        "id": n.get("id"),
                        "reason": n.get("reason"),
                        "unread": n.get("unread"),
                        "title": (n.get("subject") or {}).get("title"),
                        "type": (n.get("subject") or {}).get("type"),
                        "repo": (n.get("repository") or {}).get("full_name"),
                        "updated_at": n.get("updated_at"),
                        "url": (n.get("subject") or {}).get("url"),
                    }
                    for n in (resp.json() or [])
                    if isinstance(n, dict)
                ]
                return _json(items) if items else "no unread GitHub notifications."
            except Exception as exc:  # noqa: BLE001
                return _error(f"github notifications error: {redact_error(str(exc), 160)}")

        if target and action != "user" and not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:#\d+)?", target
        ):
            # `target` goes into an authenticated API path; "../" or "?" would
            # let the model reach other endpoints with the stored token.
            return _error("target must be 'owner/repo'")
        if not target:
            if action == "user":
                return _error("username is required for action='user'")
            return _error("target is required; connect a default repository with `/nugget setup github`")

        try:
            async with httpx.AsyncClient(timeout=12, headers=headers, follow_redirects=True) as http:
                if action == "user":
                    resp = await http.get(f"https://api.github.com/users/{quote(target)}")
                    if resp.status_code == 404:
                        return f"github user '{target}' not found"
                    resp.raise_for_status()
                    u = resp.json()
                    return _json({
                        "login": u.get("login"),
                        "name": u.get("name"),
                        "bio": u.get("bio"),
                        "public_repos": u.get("public_repos"),
                        "followers": u.get("followers"),
                        "url": u.get("html_url"),
                    })
                if action == "commits":
                    resp = await http.get(f"https://api.github.com/repos/{target}/commits?per_page=5")
                    if resp.status_code == 404:
                        return f"github repo '{target}' not found"
                    resp.raise_for_status()
                    commits = [
                        {
                            "sha": c["sha"][:7],
                            "author": (c.get("commit", {}).get("author", {}) or {}).get("name"),
                            "message": (c.get("commit", {}).get("message") or "").splitlines()[0],
                        }
                        for c in (resp.json() or [])[:5]
                    ]
                    return _json(commits)
                if action == "release":
                    resp = await http.get(f"https://api.github.com/repos/{target}/releases/latest")
                    if resp.status_code == 404:
                        return f"no releases found for '{target}'"
                    resp.raise_for_status()
                    rel = resp.json()
                    return _json({
                        "tag": rel.get("tag_name"),
                        "name": rel.get("name"),
                        "published_at": rel.get("published_at"),
                        "body": (rel.get("body") or "")[:500],
                    })
                if action == "issues":
                    resp = await http.get(f"https://api.github.com/repos/{target}/issues?state={state}&per_page=10")
                    if resp.status_code == 404:
                        return f"github repo '{target}' not found"
                    resp.raise_for_status()
                    issues = [
                        {
                            "number": i["number"],
                            "title": i.get("title"),
                            "author": (i.get("user") or {}).get("login"),
                            "state": i.get("state"),
                            "comments": i.get("comments", 0),
                            "labels": [l.get("name") for l in i.get("labels", []) if isinstance(l, dict)],
                            "created_at": i.get("created_at"),
                            "url": i.get("html_url"),
                        }
                        for i in (resp.json() or [])
                        if isinstance(i, dict) and "pull_request" not in i
                    ][:5]
                    return _json(issues) if issues else f"no {state} issues found for '{target}'"
                if action == "prs":
                    resp = await http.get(f"https://api.github.com/repos/{target}/pulls?state={state}&per_page=5")
                    if resp.status_code == 404:
                        return f"github repo '{target}' not found"
                    resp.raise_for_status()
                    prs = [
                        {
                            "number": p["number"],
                            "title": p.get("title"),
                            "author": (p.get("user") or {}).get("login"),
                            "state": p.get("state"),
                            "draft": p.get("draft", False),
                            "branch": f"{(p.get('head') or {}).get('ref')} -> {(p.get('base') or {}).get('ref')}",
                            "created_at": p.get("created_at"),
                            "url": p.get("html_url"),
                        }
                        for p in (resp.json() or [])
                        if isinstance(p, dict)
                    ][:5]
                    return _json(prs) if prs else f"no {state} pull requests found for '{target}'"
                if action in {"runs", "workflows"}:
                    resp = await http.get(f"https://api.github.com/repos/{target}/actions/runs?per_page=5")
                    if resp.status_code == 404:
                        return f"github repo '{target}' not found"
                    resp.raise_for_status()
                    runs_data = resp.json().get("workflow_runs") or []
                    runs = [
                        {
                            "id": r.get("id"),
                            "name": r.get("name"),
                            "status": r.get("status"),
                            "conclusion": r.get("conclusion"),
                            "branch": r.get("head_branch"),
                            "event": r.get("event"),
                            "created_at": r.get("created_at"),
                            "url": r.get("html_url"),
                        }
                        for r in runs_data
                        if isinstance(r, dict)
                    ][:5]
                    return _json(runs) if runs else f"no workflow runs found for '{target}'"
                if action == "issue":
                    repo = target
                    number = args.get("number")
                    if "#" in target:
                        repo, _, num_str = target.partition("#")
                        try:
                            number = int(num_str)
                        except ValueError:
                            pass
                    if not number:
                        return _error("issue number is required for action='issue'")
                    resp = await http.get(f"https://api.github.com/repos/{repo}/issues/{number}")
                    if resp.status_code == 404:
                        return f"issue #{number} not found in '{repo}'"
                    resp.raise_for_status()
                    it = resp.json()
                    return _json({
                        "number": it.get("number"),
                        "title": it.get("title"),
                        "author": (it.get("user") or {}).get("login"),
                        "state": it.get("state"),
                        "labels": [l.get("name") for l in it.get("labels", []) if isinstance(l, dict)],
                        "comments": it.get("comments", 0),
                        "created_at": it.get("created_at"),
                        "body": (it.get("body") or "")[:500],
                        "url": it.get("html_url"),
                    })
                # default action == "repo"
                resp = await http.get(f"https://api.github.com/repos/{target}")
                if resp.status_code == 404:
                    return f"github repo '{target}' not found"
                resp.raise_for_status()
                r = resp.json()
                return _json({
                    "full_name": r.get("full_name"),
                    "description": r.get("description"),
                    "stars": r.get("stargazers_count"),
                    "forks": r.get("forks_count"),
                    "open_issues": r.get("open_issues_count"),
                    "language": r.get("language"),
                    "default_branch": r.get("default_branch"),
                    "updated_at": r.get("updated_at"),
                })
        except Exception as exc:  # noqa: BLE001
            return _error(f"github api error: {redact_error(str(exc), 160)}")

    async def _push_sandbox_branch(
        self,
        args: dict[str, Any],
        ctx: ToolContext,
        repo: str,
        token: str,
    ) -> str:
        sandbox_name = str(args.get("sandbox") or "").strip()
        branch = str(args.get("branch") or "").strip()
        if not sandbox_name:
            return _error("sandbox is required for push_branch")
        if (
            not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", branch)
            or ".." in branch
            or branch.startswith(("/", "."))
            or branch.endswith(("/", ".lock"))
            or branch in {"main", "master", "HEAD"}
        ):
            return _error("branch must be a safe new branch name, not main/master")
        message = str(args.get("message") or f"boi: update {branch}").strip()[:500]
        manager = self._sandbox(ctx)
        info = manager.get(sandbox_name)
        sandbox_repo = str(info.repo or "").strip()
        if sandbox_repo:
            match = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", sandbox_repo)
            if match:
                sandbox_repo = match.group(1).removesuffix(".git")
            if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", sandbox_repo):
                repo = sandbox_repo
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            return _error("repo must be 'owner/repo', or the sandbox must be cloned from a repo")

        status = await manager.exec(sandbox_name, "git status --porcelain", timeout=30)
        if status.code != 0:
            return _error(f"sandbox {sandbox_name!r} is not a git repository")
        if not status.stdout.strip():
            return _error(f"no changes to commit in sandbox {sandbox_name!r}")

        paths: list[str] = []
        for line in status.stdout.splitlines():
            path = line[3:].strip()
            if " -> " in path:
                path = path.rsplit(" -> ", 1)[1].strip()
            path = path.strip('"')
            if path:
                paths.append(path)
        bad: list[str] = []
        for path in paths:
            lowered = path.lower()
            base = Path(path).name.lower()
            if any(
                fnmatch.fnmatch(lowered, pattern)
                or fnmatch.fnmatch(base, pattern)
                for pattern in SECRET_FILE_PATTERNS
            ):
                bad.append(f"{path} (secret-looking)")
                continue
            full = info.path / path
            try:
                if full.is_file() and full.stat().st_size > MAX_PUSH_FILE_BYTES:
                    bad.append(f"{path} (over {MAX_PUSH_FILE_BYTES} bytes)")
            except OSError:
                bad.append(f"{path} (could not stat)")
        if len(paths) > MAX_PUSH_FILES:
            bad.append(f"too many files ({len(paths)} > {MAX_PUSH_FILES})")
        if bad:
            return _error("refusing to push: " + ", ".join(bad[:8]))

        diff = await manager.exec(sandbox_name, "git diff --stat", timeout=30)
        preview = {
            "sandbox": sandbox_name,
            "repo": repo,
            "branch": branch,
            "files": paths[:MAX_PUSH_FILES],
            "status": status.stdout[:6000],
            "diff_stat": diff.stdout[:3000],
            "hint": "call again with confirm=true to commit, push and optionally open the PR",
        }
        if bool(args.get("preview", False)) or not bool(args.get("confirm", False)):
            return _json(preview)

        configured = await manager.exec(
            sandbox_name,
            "git config --local --includes --list",
            timeout=30,
        )
        risky = risky_git_config(configured.stdout)
        if risky:
            return _error(
                "refusing to push: the sandbox git config sets "
                + ", ".join(f"`{inline_code(str(key))}`" for key in risky[:6])
                + ", which can redirect the credential. remove it and try again."
            )

        commit = await manager.exec(
            sandbox_name,
            "git add -A && "
            "git -c core.hooksPath=/dev/null "
            "-c user.email=boi@localhost "
            f"-c user.name={shlex.quote(assistant_name(ctx.settings, ctx.db))} "
            f"commit --no-verify -m {shlex.quote(message)}",
            timeout=60,
        )
        if commit.code != 0:
            return _error(
                f"git commit failed: {(commit.stderr or commit.stdout)[:800]}"
            )

        # Keep the askpass helper outside the sandbox: repo code or a
        # background job must not be able to replace the script that reads
        # GITHUB_TOKEN.
        askpass_dir = Path(tempfile.mkdtemp(prefix="nugget-askpass-"))
        askpass = askpass_dir / "git-askpass.sh"
        askpass.write_text(ASKPASS_SCRIPT, encoding="utf-8")
        askpass.chmod(0o700)
        try:
            push = await manager.exec(
                sandbox_name,
                "git -c credential.helper= -c core.hooksPath=/dev/null "
                f"-c core.askPass={shlex.quote(str(askpass))} "
                # Push to an explicit GitHub URL, never the sandbox's `origin`:
                # the agent can repoint that, and the token would follow it.
                f"push --no-verify {shlex.quote(f'https://github.com/{repo}.git')} "
                f"HEAD:refs/heads/{branch}",
                timeout=120,
                extra_env={
                    "GITHUB_TOKEN": token,
                    "GIT_ASKPASS": str(askpass),
                    "GIT_TERMINAL_PROMPT": "0",
                    # The sandbox's local config was checked above; ignore the
                    # bot account's global and system git config too.
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_SYSTEM": os.devnull,
                },
            )
        finally:
            shutil.rmtree(askpass_dir, ignore_errors=True)
        if push.code != 0:
            return _error(f"git push failed: {(push.stderr or push.stdout)[:1000]}")

        result = f"pushed `{inline_code(str(branch))}` to `{inline_code(str(repo))}`."
        if bool(args.get("open_pr", False)):
            pr = await self._tool_github_write(
                {
                    "action": "create_pr",
                    "repo": repo,
                    "title": str(args.get("title") or message),
                    "head": branch,
                    "base": str(args.get("base") or ""),
                    "body": str(args.get("body") or ""),
                },
                ctx,
            )
            result = f"{result}\n{pr}"
        return result

    async def _tool_github_write(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("change GitHub")
        if not ctx.is_dm:
            return _error("github_write is only permitted in direct messages")
        action = str(args.get("action") or "").lower().strip()
        github = integrations.github_config(ctx.db, ctx.settings)
        token = (github.get("token") or "").strip()
        if not token:
            return _error("github isn't connected. use `/nugget setup github` to add a token.")
        repo = str(args.get("repo") or github.get("repo") or "").strip()
        if repo.startswith(("http://", "https://")):
            repo = _default_repo(ctx.settings, ctx.db)
        if action == "push_branch":
            return await self._push_sandbox_branch(args, ctx, repo, token)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            return _error("repo must be 'owner/repo'")

        def number_arg() -> int | None:
            try:
                value = _int_arg(args, "number", 0, -2**31, 2**31 - 1)
            except (TypeError, ValueError):
                return None
            return value if value > 0 else None

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "chicen-nugget-bot",
        }
        base = f"https://api.github.com/repos/{repo}"
        try:
            async with httpx.AsyncClient(timeout=20.0) as http:
                if action == "create_pr":
                    title = str(args.get("title") or "").strip()
                    head = str(args.get("head") or "").strip()
                    if not title or not head:
                        return _error("title and head are required for create_pr")
                    base_branch = str(args.get("base") or "").strip()
                    if not base_branch:
                        repo_resp = await http.get(base, headers=headers)
                        if repo_resp.status_code < 400:
                            base_branch = str(
                                (repo_resp.json() or {}).get("default_branch") or "main"
                            )
                        else:
                            base_branch = "main"
                    payload = {
                        "title": title,
                        "head": head,
                        "base": base_branch,
                        "body": str(args.get("body") or "")[:20000],
                        "draft": bool(args.get("draft", False)),
                    }
                    resp = await http.post(f"{base}/pulls", headers=headers, json=payload)
                elif action == "create_issue":
                    title = str(args.get("title") or "").strip()
                    if not title:
                        return _error("title is required for create_issue")
                    labels = args.get("labels") or []
                    payload = {
                        "title": title,
                        "body": str(args.get("body") or "")[:20000],
                        "labels": [str(label) for label in labels][:20]
                        if isinstance(labels, list)
                        else [],
                    }
                    resp = await http.post(f"{base}/issues", headers=headers, json=payload)
                elif action == "comment":
                    number = number_arg()
                    body = str(args.get("body") or "").strip()
                    if not number or not body:
                        return _error("number and body are required for comment")
                    resp = await http.post(
                        f"{base}/issues/{number}/comments",
                        headers=headers,
                        json={"body": body[:20000]},
                    )
                elif action == "review":
                    number = number_arg()
                    if not number:
                        return _error("number is required for review")
                    event = str(args.get("event") or "COMMENT").upper()
                    if event not in {"APPROVE", "REQUEST_CHANGES", "COMMENT"}:
                        return _error("event must be APPROVE, REQUEST_CHANGES or COMMENT")
                    payload = {"event": event, "body": str(args.get("body") or "")[:20000]}
                    resp = await http.post(
                        f"{base}/pulls/{number}/reviews", headers=headers, json=payload
                    )
                elif action in {"close", "reopen"}:
                    number = number_arg()
                    if not number:
                        return _error(f"number is required for {action}")
                    if action == "close" and not bool(args.get("confirm", False)):
                        return _error("closing a PR needs confirm=true and an explicit owner request")
                    resp = await http.patch(
                        f"{base}/pulls/{number}",
                        headers=headers,
                        json={"state": "closed" if action == "close" else "open"},
                    )
                elif action == "merge":
                    number = number_arg()
                    if not number:
                        return _error("number is required for merge")
                    if not bool(args.get("confirm", False)):
                        return _error("merging needs confirm=true and an explicit owner request")
                    method = str(args.get("method") or "squash").lower()
                    if method not in {"merge", "squash", "rebase"}:
                        return _error("method must be merge, squash or rebase")
                    resp = await http.put(
                        f"{base}/pulls/{number}/merge",
                        headers=headers,
                        json={"merge_method": method},
                    )
                else:
                    return _error(f"unknown action: {action}")

                if resp.status_code >= 400:
                    detail = redact_error(resp.text, 500)
                    return _error(f"github {action} failed ({resp.status_code}): {detail}")
                data = resp.json() if getattr(resp, "content", b"") else {}
                if action in {"create_pr", "create_issue"}:
                    return _json(
                        {
                            "action": action,
                            "number": data.get("number"),
                            "url": data.get("html_url"),
                            "state": data.get("state"),
                        }
                    )
                if action == "merge":
                    return _json({"merged": data.get("merged"), "message": data.get("message")})
                return _json(
                    {
                        "action": action,
                        "number": number_arg(),
                        "ok": True,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            return _error(f"github write failed: {redact_error(str(exc), 160)}")

    async def _tool_run_code(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("run code on the host")
        if not ctx.is_dm:
            return _error("run_code is only permitted in direct messages")
        code = str(args.get("code") or "").strip()
        if not code:
            return _error("code is required")
        if len(code) > 20_000:
            return _error("code is too long (max 20000 characters)")
        # ponytail: for multi-tenant code execution, upgrade to Sandbox SDK or gVisor container.
        env = safe_env()
        env["PYTHONPATH"] = ""
        # Point HOME at an empty dir so host-run snippets cannot read the bot
        # user's real home (ssh keys, cloud credentials, the repo's .env).
        empty_home = tempfile.mkdtemp(prefix="nugget-home-")
        env["HOME"] = empty_home
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-c",
                code,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=empty_home,
                start_new_session=True,
                preexec_fn=make_child_limits(cpu_seconds=10),
            )
            captured = await communicate_capped(
                proc, timeout=5.0, max_bytes=64_000, kill_group=True
            )
            stdout = captured.stdout.decode(errors="replace").strip()
            stderr = captured.stderr.decode(errors="replace").strip()
            if captured.timed_out:
                return _error("code execution timed out after 5.0 seconds")
            if proc.returncode != 0:
                err_msg = stderr or stdout or f"exited with code {proc.returncode}"
                return f"execution failed (exit {proc.returncode}):\n{err_msg}"[:MAX_TOOL_RESULT]
            output = stdout or "(finished with no output)"
            if captured.truncated:
                output += "\n…(output truncated)"
            return output[:MAX_TOOL_RESULT]
        except Exception as exc:  # noqa: BLE001
            return _error(f"execution failed: {redact_error(str(exc), 160)}")
        finally:
            shutil.rmtree(empty_home, ignore_errors=True)

    async def _tool_inspect_code(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can inspect local code")
        action = str(args.get("action") or "read").lower().strip()
        repo_root = Path(__file__).resolve().parents[2]
        rel_path = str(args.get("path") or "").strip().lstrip("/")
        target_path = (repo_root / rel_path).resolve() if rel_path else repo_root

        try:
            target_path.relative_to(repo_root)
        except ValueError:
            return _error("access denied: path escapes repository root")

        forbidden_names = {".env", "id_rsa", "id_ed25519"}
        forbidden_exts = {".pem", ".key", ".db", ".sqlite", ".sqlite3"}

        forbidden_dirs = {"data", "logs", "instances", ".git"}

        def is_forbidden(p: Path) -> bool:
            name = p.name.lower()
            if name in forbidden_names or name.startswith(".env"):
                return True
            if p.suffix.lower() in forbidden_exts:
                return True
            # sqlite sidecars and timestamped backups (bot.db-wal, bot.db.bak.123)
            if ".db" in name or ".sqlite" in name:
                return True
            try:
                parts = p.resolve().relative_to(repo_root).parts
            except ValueError:
                return True
            return bool(parts) and parts[0].lower() in forbidden_dirs

        if action == "list":
            if not target_path.exists():
                return _error(f"path not found: {rel_path}")
            if target_path.is_file():
                if is_forbidden(target_path):
                    return _error("access denied: sensitive file")
                return f"file: {target_path.relative_to(repo_root)} ({target_path.stat().st_size} bytes)"
            try:
                return (await asyncio.wait_for(
                    asyncio.to_thread(_inspect_list_sync, target_path, repo_root, is_forbidden),
                    timeout=_INSPECT_SEARCH_TIMEOUT,
                ))[:MAX_TOOL_RESULT]
            except TimeoutError:
                return _error("list timed out")
            except Exception as exc:
                return _error(f"failed to list directory: {redact_error(str(exc), 160)}")

        if action == "read":
            if not target_path.exists() or not target_path.is_file():
                return _error(f"file not found: {rel_path}")
            if is_forbidden(target_path):
                return _error("access denied: sensitive file")
            # reading is blocking and uncapped files can be huge: refuse big
            # files instead of pulling them into memory on the event loop
            try:
                if target_path.stat().st_size > 2_000_000:
                    return _error("file is too large to read whole; use search instead")
                offset = _int_arg(args, "offset", 1, 1, 100000)
                limit = _int_arg(args, "limit", 150, 1, 500)
                return (await asyncio.wait_for(
                    asyncio.to_thread(_inspect_read_sync, target_path, offset, limit),
                    timeout=_INSPECT_SEARCH_TIMEOUT,
                ))[:MAX_TOOL_RESULT]
            except TimeoutError:
                return _error("read timed out")
            except Exception as exc:
                return _error(f"failed to read file: {redact_error(str(exc), 160)}")

        if action == "search":
            pattern = str(args.get("pattern") or "").strip()
            if not pattern:
                return _error("pattern is required for search")
            # The walk + regex over the repo is blocking, so it runs in a
            # worker thread with a hard timeout: a pathological (backtracking)
            # pattern must not freeze the single-process event loop or hang
            # the turn forever.
            try:
                return (await asyncio.wait_for(
                    asyncio.to_thread(_inspect_search_sync, repo_root, pattern, is_forbidden),
                    timeout=_INSPECT_SEARCH_TIMEOUT,
                ))[:MAX_TOOL_RESULT]
            except TimeoutError:
                return _error("search timed out (the pattern may be too complex)")
            except Exception as exc:
                return _error(f"search failed: {redact_error(str(exc), 160)}")

        return _error(f"unknown action: {action}")

    async def _resolve_clone_url(self, raw_url: str) -> tuple[str, str]:
        """Return (clone_url, error). Shared by clone_repo and sandbox."""
        raw_url = (raw_url or "").strip()
        if not raw_url:
            return "", "repo_url is required"
        if raw_url.startswith("-") or any(ch in raw_url for ch in (";", "&", "|", "`", "$", "\n")):
            return "", "invalid repo_url"
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw_url):
            return f"https://github.com/{raw_url}.git", ""
        if raw_url.startswith(("https://", "http://")):
            parsed = urlparse(raw_url)
            if not parsed.hostname or await self._is_private_host(parsed.hostname):
                return "", "invalid or private repository host"
            if parsed.username or parsed.password:
                return "", "repo URLs with embedded credentials are not allowed"
            return raw_url, ""
        return "", "only https:// or 'owner/repo' GitHub URLs are allowed"

    async def _clone_into(self, dest: Path, clone_url: str, *, timeout: float = 25.0) -> str:
        """Clone into dest. Returns an error string, or '' on success."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-c",
                "core.symlinks=false",
                "-c",
                "protocol.file.allow=never",
                "-c",
                "http.followRedirects=false",
                "clone",
                "--depth",
                "1",
                "--single-branch",
                clone_url,
                str(dest),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # own process group, so a timed-out clone takes its
                # git-remote-https child down with it instead of leaving it
                # running and writing into the sandbox
                start_new_session=True,
                env={
                    **safe_env(),
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
            )
            captured = await communicate_capped(
                proc, timeout=timeout, max_bytes=64_000, kill_group=True
            )
        except Exception as exc:  # noqa: BLE001
            return f"failed to run git clone: {redact_error(str(exc), 160)}"
        if captured.timed_out:
            return f"git clone timed out after {int(timeout)}s"
        if proc.returncode != 0:
            return captured.stderr.decode(errors="replace").strip() or f"git clone exited with code {proc.returncode}"
        return ""

    async def _tool_clone_repo(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can clone repositories")
        clone_url, err = await self._resolve_clone_url(str(args.get("repo_url") or ""))
        if err:
            return _error(err)
        action = str(args.get("action") or "list").lower().strip()
        # ponytail: one-shot clones use a temporary directory and disappear after
        # the call. use `sandbox` for work that needs to survive across turns.
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = (Path(tmpdir) / "repo").resolve()
            err = await self._clone_into(dest, clone_url)
            if err:
                return _error(f"clone failed: {err}")

            manager = SandboxManager(Path(tmpdir))
            try:
                if action == "list":
                    return manager.list_files("repo", str(args.get("path") or ""))[:MAX_TOOL_RESULT]
                if action == "read":
                    return manager.read(
                        "repo",
                        str(args.get("path") or ""),
                        offset=_int_arg(args, "offset", 1, 1, 100000),
                        limit=_int_arg(args, "limit", 150, 1, 1000),
                    )[:MAX_TOOL_RESULT]
                if action == "search":
                    # In a worker thread with a hard timeout: a slow or
                    # backtracking regex must neither freeze the single-process
                    # event loop nor hang this turn forever.
                    try:
                        return (await asyncio.wait_for(
                            asyncio.to_thread(
                                manager.search, "repo", str(args.get("pattern") or "")
                            ),
                            timeout=20.0,
                        ))[:MAX_TOOL_RESULT]
                    except TimeoutError:
                        return _error("search timed out (the pattern may be too complex)")
            except SandboxError as exc:
                return _error(str(exc))
            return _error(f"unknown action: {action}")

    def _sandbox(self, ctx: ToolContext) -> SandboxManager:
        settings = ctx.settings
        base = Path(
            getattr(settings, "sandbox_dir", None)
            or (Path(settings.data_dir) / "sandboxes")
        )
        root = base
        if not ctx.is_owner:
            # Co-admins get their own sandbox namespace. Keep it *outside* the
            # owner's root so retention/prune and workspace listings stay
            # separate, and so an admin can never open an owner workspace by
            # guessing its name.
            user_key = re.sub(r"[^a-z0-9_-]+", "-", (ctx.user_id or "unknown").lower())
            root = base.parent / f"{base.name}-by-user" / (user_key or "unknown")
        return SandboxManager(
            root,
            max_workspaces=int(getattr(settings, "sandbox_max_workspaces", 20) or 20),
            exec_timeout=int(getattr(settings, "sandbox_exec_timeout", 120) or 120),
            max_exec_timeout=int(getattr(settings, "sandbox_max_exec_timeout", 600) or 600),
            min_free_bytes=int(
                max(0.0, float(getattr(settings, "storage_min_free_gb", 1.0) or 1.0)) * 1024**3
            ),
        )

    @staticmethod
    def _sandbox_time(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=tzinfo()).isoformat(timespec="seconds")

    async def _tool_sandbox(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("use sandboxes")
        if not ctx.is_dm:
            return _error("sandbox is only permitted in direct messages")

        action = str(args.get("action") or "").lower().strip()
        raw_name = str(args.get("name") or "").strip()
        manager = self._sandbox(ctx)

        # Small ergonomic win: most actions can target the newest workspace
        # without making the model repeat its name every turn. Delete still
        # requires an explicit name so a stray call can't nuke the latest box.
        if action in {
            "exec",
            "read",
            "write",
            "edit",
            "diff",
            "upload",
            "list_files",
            "search",
            "info",
        } and not raw_name:
            recent = manager.list()
            if not recent:
                return _error("no sandboxes yet; create one first")
            raw_name = recent[0].name

        try:
            if action == "create":
                repo_url = str(args.get("repo_url") or "").strip()
                if not raw_name and not repo_url:
                    return _error("name or repo_url is required for create")
                if not raw_name:
                    raw_name = repo_url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
                name = safe_name(raw_name)
                clone_url = ""
                if repo_url:
                    clone_url, err = await self._resolve_clone_url(repo_url)
                    if err:
                        return _error(err)
                info = manager.create(name, repo=repo_url or None)
                if clone_url:
                    err = await self._clone_into(info.path, clone_url, timeout=120.0)
                    if err:
                        manager.delete(name)
                        return _error(f"clone failed: {err}")
                return _json(
                    {
                        "sandbox": name,
                        "repo": repo_url or None,
                        "created": self._sandbox_time(info.created),
                        "hint": "use action=exec, read, write, edit, upload, list_files or search, then delete when done",
                    }
                )

            if action == "list":
                infos = manager.list()
                return _json(
                    {
                        "sandboxes": [
                            {
                                "name": info.name,
                                "repo": info.repo,
                                "created": self._sandbox_time(info.created),
                                "updated": self._sandbox_time(info.updated),
                            }
                            for info in infos
                        ],
                        "disk_free_bytes": manager.disk_free(),
                        "max_workspaces": manager.max_workspaces,
                    }
                )

            if action == "jobs":
                return _json({"jobs": manager.list_jobs(raw_name or None)})

            if action == "job":
                job_id = str(args.get("job_id") or "").strip()
                if not job_id:
                    return _error("job_id is required for action='job'")
                return _json(manager.job_status(job_id))

            if not raw_name:
                return _error(f"name is required for action={action}")
            name = safe_name(raw_name)

            if action == "info":
                info = manager.get(name)
                return _json(
                    {
                        "sandbox": info.name,
                        "repo": info.repo,
                        "created": self._sandbox_time(info.created),
                        "updated": self._sandbox_time(info.updated),
                    }
                )

            if action == "exec":
                if bool(args.get("background", False)):
                    meta = await manager.start_job(
                        name,
                        str(args.get("command") or ""),
                        cwd=str(args.get("cwd") or "").strip() or None,
                        timeout=(_int_arg(args, "timeout", 0, 0, 600) or None),
                    )
                    return _json(
                        {
                            "job_id": meta["job_id"],
                            "sandbox": name,
                            "status": "running",
                            "hint": "use action=job to check it",
                        }
                    )
                result = await manager.exec(
                    name,
                    str(args.get("command") or ""),
                    cwd=str(args.get("cwd") or "").strip() or None,
                    timeout=(_int_arg(args, "timeout", 0, 0, 600) or None),
                )
                return _json(
                    {
                        "sandbox": name,
                        "exit_code": result.code,
                        "stdout": result.stdout[:3000],
                        "stderr": result.stderr[:3000],
                        "timed_out": result.timed_out,
                        "truncated": result.truncated,
                        "cwd": result.cwd,
                    }
                )

            if action == "read":
                return manager.read(
                    name,
                    str(args.get("path") or ""),
                    offset=_int_arg(args, "offset", 1, 1, 100000),
                    limit=_int_arg(args, "limit", 150, 1, 1000),
                )[:MAX_TOOL_RESULT]

            if action == "write":
                return manager.write(
                    name,
                    str(args.get("path") or ""),
                    str(args.get("content") or ""),
                    append=bool(args.get("append", False)),
                )

            if action == "edit":
                return manager.edit(
                    name,
                    str(args.get("path") or ""),
                    str(args.get("find") or ""),
                    str(args.get("replace") or ""),
                    count=_int_arg(args, "count", 0, 0, 10000),
                )

            if action == "diff":
                result = await manager.exec(
                    name,
                    "git diff --no-color -- .",
                    cwd=str(args.get("cwd") or "").strip() or None,
                    timeout=60,
                )
                return _json(
                    {
                        "sandbox": name,
                        "exit_code": result.code,
                        "diff": result.stdout[:6000],
                        "stderr": result.stderr[:1000],
                    }
                )

            if action == "upload":
                file_name, data = manager.file_bytes(
                    name, str(args.get("path") or "")
                )
                safe_file = re.sub(r"[^A-Za-z0-9._-]+", "-", str(args.get("filename") or file_name)).strip(".-")
                safe_file = safe_file or file_name
                if not ctx.channel_id:
                    return _error("no channel or dm context to upload to")
                try:
                    await ctx.client.files_upload_v2(
                        channel=ctx.channel_id,
                        thread_ts=ctx.thread_ts,
                        file=data,
                        filename=safe_file,
                        initial_comment=f":paperclip: `{inline_code(str(safe_file))}` from sandbox `{inline_code(str(name))}`",
                    )
                except Exception as exc:  # noqa: BLE001
                    return _error(f"couldn't upload {safe_file}: {redact_error(str(exc), 160)}")
                return f"uploaded {safe_file} ({len(data)} bytes)"

            if action == "list_files":
                return manager.list_files(
                    name, str(args.get("path") or "")
                )[:MAX_TOOL_RESULT]

            if action == "search":
                # In a worker thread: a slow/backtracking regex must not
                # freeze the single-process event loop.
                return (await asyncio.to_thread(
                    manager.search, name, str(args.get("pattern") or "")
                ))[:MAX_TOOL_RESULT]

            if action == "delete":
                deleted = manager.delete(name)
                return _json({"deleted": deleted})

            return _error(f"unknown action: {action}")
        except (SandboxError, ValueError, OSError) as exc:
            return _error(str(exc))


    async def _tool_hacker_news(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can browse hacker news")
        category = str(args.get("category") or "top").lower().strip()
        if category not in {"top", "new", "best", "ask", "show"}:
            category = "top"
        limit = _int_arg(args, "limit", 5, 1, 10)
        try:
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get(f"https://hacker-news.firebaseio.com/v0/{category}stories.json")
                resp.raise_for_status()
                ids = (resp.json() or [])[:limit]
                tasks = [http.get(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json") for item_id in ids]
                item_resps = await asyncio.gather(*tasks, return_exceptions=True)
                stories = []
                for res in item_resps:
                    if isinstance(res, httpx.Response) and res.status_code == 200:
                        d = res.json()
                        if d and not d.get("deleted"):
                            stories.append({
                                "title": d.get("title"),
                                "score": d.get("score"),
                                "by": d.get("by"),
                                "url": d.get("url") or f"https://news.ycombinator.com/item?id={d.get('id')}",
                                "comments_url": f"https://news.ycombinator.com/item?id={d.get('id')}",
                                "descendants": d.get("descendants", 0),
                            })
                return _json(stories)
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to fetch hacker news: {redact_error(str(exc), 160)}")

    async def _tool_http_status(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can inspect http status")
        raw = str(args.get("url") or "").strip()
        if not raw:
            return _error("url is required")
        if not raw.startswith(("http://", "https://")):
            raw = f"https://{raw}"
        parsed = urlparse(raw)
        if not parsed.hostname:
            return _error("invalid url or hostname")
        if await self._is_private_host(parsed.hostname):
            return _error("private IP addresses are blocked")
        try:
            start = time.perf_counter()
            # Read response headers only. A status check never needs the
            # body, and a large body should not be buffered here.
            async with public_http(
                timeout=15,
                follow_redirects=True,
                headers={"User-Agent": "chicen-nugget-bot/1.0"},
            ) as http, http.stream("GET", raw) as resp:
                    duration_ms = round((time.perf_counter() - start) * 1000)
                    return _json({
                        "url": raw,
                        "final_url": str(resp.url),
                        "status_code": resp.status_code,
                        "latency_ms": duration_ms,
                        "server": resp.headers.get("server"),
                        "content_type": resp.headers.get("content-type"),
                        "content_length": resp.headers.get("content-length"),
                        "redirects": len(resp.history),
                    })
        except Exception as exc:  # noqa: BLE001
            return _error(f"http check failed: {redact_error(str(exc), 160)}")

    async def _tool_dog_fact(self, args: dict[str, Any], ctx: ToolContext) -> str:
        try:
            async with httpx.AsyncClient(timeout=8, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get("https://dogapi.dog/api/v2/facts")
                resp.raise_for_status()
                data = resp.json()
                facts = data.get("data") or []
                if facts:
                    fact = facts[0].get("attributes", {}).get("body", "")
                    if fact:
                        return f":dog: dog fact: {fact}"
            return "dogs are loyal, intelligent, and awesome companions."
        except Exception as exc:  # noqa: BLE001
            return _error(f"failed to fetch dog fact: {redact_error(str(exc), 160)}")

    async def _tool_taco_recipe(self, args: dict[str, Any], ctx: ToolContext) -> str:
        theme = str(args.get("theme") or "").lower().strip()
        shells = [
            "charred white corn tortilla",
            "crispy yellow corn shell",
            "warm handmade flour tortilla",
            "parmesan cheese shell",
            "crispy blue corn tortilla",
        ]
        proteins = {
            "spicy": ("Ghost Pepper Barbacoa", "slow-braised chipotle shredded beef infused with roasted ghost pepper"),
            "breakfast": ("Morning Chorizo Crunch", "crispy chorizo, fluffy scrambled eggs, diced hash browns"),
            "birria": ("Guajillo Birria de Res", "slow-cooked beef shank bathed in dried chiles with a cup of rich consommé for dipping"),
            "crispy": ("Baja Crispy Beer-Battered Cod", "crispy golden fish fillet with sea salt and fresh Mexican oregano"),
            "vegan": ("Charred Adobo Jackfruit & Black Bean", "smoky shredded jackfruit simmered in citrus adobo and cumin black beans"),
            "street": ("Classic Citrus Carnitas", "pork shoulder confited in lard with orange peel, mexican cinnamon, and bay leaves"),
        }
        name, filling = proteins.get(theme, random.choice(list(proteins.values())))
        salsas = [
            "Charred Habanero & Pineapple Salsa",
            "Roasted Tomatillo Salsa Verde",
            "Creamy Chipotle Crema",
            "Smoky Salsa Roja",
            "Avocado Cilantro Crema",
        ]
        toppings = [
            "finely diced white onion & cilantro",
            "crumbled cotija cheese",
            "pickled red onions",
            "radish wheels",
            "crushed chicharrones",
            "squeeze of fresh key lime",
        ]
        chosen_shell = random.choice(shells)
        chosen_salsa = random.choice(salsas)
        chosen_toppings = random.sample(toppings, 3)
        return (
            f":taco: *{name}*\n"
            f"- *Shell:* {chosen_shell}\n"
            f"- *Filling:* {filling}\n"
            f"- *Salsa:* {chosen_salsa}\n"
            f"- *Toppings:* {', '.join(chosen_toppings)}\n"
            f"- *Pro Tip:* Toast your tortillas on a smoking hot comal with a splash of beef fat or lime juice."
        )

    async def _tool_urban_dict(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not ctx.is_dm:
            # Urban Dictionary is unmoderated, so it stays out of shared
            # channels where the workspace includes people of all ages.
            return _error("urban dictionary is dm-only. ask me in a dm.")
        term = str(args.get("term") or "").strip()
        if not term:
            return _error("term is required")
        try:
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "chicen-nugget-bot"}) as http:
                resp = await http.get(f"https://api.urbandictionary.com/v0/define?term={quote(term)}")
                resp.raise_for_status()
                data = resp.json()
            entries = data.get("list") or []
            if not entries:
                return f"no urban dictionary definitions found for '{term}'"
            top = entries[0]
            defn = re.sub(r"[\[\]]", "", top.get("definition") or "")
            example = re.sub(r"[\[\]]", "", top.get("example") or "")
            thumbs_up = top.get("thumbs_up", 0)
            thumbs_down = top.get("thumbs_down", 0)
            res = f"*Urban Dictionary: {top.get('word')}* (+{thumbs_up}/-{thumbs_down})\n\n{defn}"
            if example:
                res += f"\n\n*Example:*\n_{example}_"
            return res[:MAX_TOOL_RESULT]
        except Exception as exc:  # noqa: BLE001
            return _error(f"urban dictionary lookup failed: {redact_error(str(exc), 160)}")

    async def _tool_image_access(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can manage image access")
        action = str(args.get("action") or "list").lower().strip()
        settings = ctx.settings
        env_users = sorted(settings.image_user_ids)
        runtime_users = sorted(image_access.extra(ctx.db))

        if action == "list":
            return _json(
                {
                    "from_env": env_users,
                    "added_at_runtime": runtime_users,
                    "admins": sorted(settings.admin_user_ids),
                }
            )

        raw = str(args.get("user") or "").strip()
        user_id = re.sub(r"[<@>]", "", raw).split("|")[0].strip()
        if not re.fullmatch(r"[UW][A-Z0-9]{6,}", user_id):
            return _error("pass a Slack user id or @mention")

        if action == "add":
            if settings.is_admin(user_id):
                return f"<@{user_id}> is already an admin and always has access"
            image_access.add(ctx.db, user_id)
            return f"added <@{user_id}> to the image allowlist"
        if action == "remove":
            image_access.remove(ctx.db, user_id)
            if settings.is_admin(user_id):
                return f"<@{user_id}> is an admin, so admin access still applies"
            return f"removed <@{user_id}> from the image allowlist"
        return _error("action must be list, add or remove")

    async def _tool_bot_config(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can view or change bot settings")
        action = str(args.get("action") or "list").lower().strip()
        raw_key = str(args.get("key") or "").strip().lower()
        value = str(args.get("value") or "").strip()
        raw_chan = str(args.get("channel") or "").strip()
        channel_id = (await self._resolve_channel(ctx, raw_chan)) if raw_chan else None

        key_aliases = {
            "recap": "recaps",
            "daily_recap": "recaps",
            "daily_recaps": "recaps",
            "recap_channel": "recap_channel_id",
            "recap_chan": "recap_channel_id",
            "recap_private_channel": "recap_private_channel_id",
            "private_recap_channel": "recap_private_channel_id",
            "digest": "daily_digest",
            "watch": "watched_channel_ids",
            "watched": "watched_channel_ids",
            "watched_channels": "watched_channel_ids",
            "welcomer_channels": "watched_channel_ids",
            "welcome": "welcome_message",
            "welcome_text": "welcome_message",
            "greeting": "welcome_message",
            "ping_group": "usergroup_id",
            "pinggroup": "usergroup_id",
            "ping_prompt": "usergroup_prompt_text",
            "access": "tier2",
            "tier2_channel": "access_channel_id",
            "access_channel": "access_channel_id",
            "admin_channel": "admin_channel_id",
            "admin_chan": "admin_channel_id",
            "admin_channel_id": "admin_channel_id",
            "ambient": "ambient_ai",
            "ambient_channels": "ambient_channels",
            "ambient_channel": "ambient_channels",
            "ambient_whitelist": "ambient_channels",
            "ambient_allowed_channels": "ambient_channels",
            "weather": "weather_location",
            "updates": "personal_updates",
            "personal": "personal_updates",
            "threads": "thread_followups",
            "github": "github_username",
            "gh_user": "github_username",
            "model": "ai_model",
            "bot_model": "ai_model",
            "provider": "ai_provider",
            "api_style": "ai_provider",
            "main_provider": "ai_provider",
            "fallback_model": "ai_fallback_model",
            "fallback_provider": "ai_router_provider",
            "router_provider": "ai_router_provider",
            "jev_fallback": "ai_jev_fallback_models",
            "fallback_tools": "ai_router_model_tools",
            "fallback_default_tools": "ai_router_supports_tools",
            "fallback_model_tools": "ai_router_model_tools",
            "fallback_tool_models": "ai_router_model_tools",
            "assistant_model": "ai_assistant_model",
            "boi_model": "ai_assistant_model",
            "boi_fast_model": "ai_assistant_fast_model",
            "boi_fast_fallback_model": "ai_assistant_fast_fallback_model",
            "fast_model": "ai_assistant_fast_model",
            "boi_fallback_model": "ai_assistant_fallback_model",
            "code_model": "ai_code_model",
            "code_fallback_model": "ai_code_fallback_model",
            "google_token": "google_access_token",
            "google_auth": "google_access_token",
            "google_redirect": "google_redirect_uri",
            "mac_url": "mac_bridge_url",
            "mac_token": "mac_bridge_token",
            "github_token": "github_token",
            "gh_token": "github_token",
            "github_repo": "repo_url",
            "repo": "repo_url",
            "email_host": "imap_host",
            "email_port": "imap_port",
            "email_user": "imap_user",
            "email_password": "imap_password",
            "voice": "tts_voice",
            "language": "tts_language",
            "tts": "tts_model",
            "image_model": "imagine_model",
            "imagine": "imagine_model",
            "memory_days": "memory_retention_days",
            "sandbox_days": "sandbox_ttl_days",
            "min_free_gb": "storage_min_free_gb",
            "autojoin": "auto_join_channels",
            "approval_timeout": "approval_timeout_minutes",
            "progress": "progress_messages",
            "anchor_approvals": "anchor_approvals",
            "anchor_expiry": "anchor_proposal_expiry_days",
            "stream": "stream_replies",
            "wrap_up": "wrapup",
            "wrapup_time": "wrapup_time",
            "morning_time": "morning_time",
            "sky_time": "sky_time",
            "weekly_time": "weekly_time",
            "news_interval": "news_interval",
            "hackatime_interval": "hackatime_interval",
        }
        key = key_aliases.get(raw_key, raw_key)
        known_keys = [
            "recaps",
            "recap_channel_id",
            "recap_private_channel_id",
            "daily_digest",
            "welcomer",
            "watched_channel_ids",
            "welcome_message",
            "welcome_public",
            "welcome_dm",
            "welcome_dm_enabled",
            "welcome_dm_once",
            "welcome_thread_reply",
            "welcome_thread_text",
            "welcome_ping_auto_add",
            "welcome_ping_button",
            "welcome_ping",
            "usergroup_id",
            "usergroup_prompt",
            "usergroup_prompt_text",
            "usergroup_prompt_once",
            "tier2",
            "access_channel_id",
            "admin_channel_id",
            "ambient_ai",
            "ambient_channels",
            "thread_followups",
            "personal_updates",
            "weather_location",
            "github_username",
            "ai_model",
            "ai_provider",
            "ai_fallback_model",
            "ai_assistant_model",
            "ai_assistant_fast_model",
            "ai_assistant_fast_fallback_model",
            "ai_assistant_fallback_model",
            "ai_code_model",
            "ai_code_fallback_model",
            "ai_router_base_url",
            "ai_router_models",
            "ai_jev_fallback_models",
            "ai_router_provider",
            "ai_router_supports_tools",
            "ai_router_model_tools",
            "tts_model",
            "tts_voice",
            "tts_language",
            "tts_style",
            "tts_max_chars",
            "transcribe_model",
            "transcribe_fallback_model",
            "imagine_model",
            "imagine_fallback_model",
            "imagine_cost_usd",
            "watch_github_ci",
            "watch_github_notifications",
            "watch_email",
            "watch_urls",
            "watch_github_ci_interval",
            "watch_github_notifications_interval",
            "watch_email_interval",
            "watch_url_interval",
            "memory_retention_days",
            "sandbox_ttl_days",
            "storage_min_free_gb",
            "auto_join_channels",
            "approval_timeout_minutes",
            "progress_messages",
            "anchor_approvals",
            "anchor_proposal_expiry_days",
            "stream_replies",
            "wrapup",
            "wrapup_time",
            "morning",
            "morning_time",
            "sky",
            "sky_time",
            "weekly",
            "weekly_time",
            "news",
            "news_interval",
            "hackatime_watch",
            "hackatime_interval",
            "sky_planets",
            "holiday_country",
            "google_access_token",
            "google_refresh_token",
            "google_client_id",
            "google_client_secret",
            "google_redirect_uri",
            "mac_bridge_url",
            "mac_bridge_token",
            "github_token",
            "repo_url",
            "imap_host",
            "imap_port",
            "imap_user",
            "imap_password",
        ]

        secret_keys = integrations.SECRET_CONFIG_KEYS

        if action == "list":
            lines = ["current bot runtime settings:"]
            for k in known_keys:
                db_val = ctx.db.kv_get(f"config:{k}")
                if db_val is not None and (
                    k in secret_keys or k in _CREDENTIAL_DESTINATION_KEYS
                ):
                    status = integrations.mask_secret(db_val)
                elif db_val is not None:
                    status = f"`{inline_code(str(db_val))}`"
                else:
                    status = "(default)"
                lines.append(f"- *{k}*: {status}")
            if ctx.db and hasattr(ctx.db, "kv_prefix"):
                for ok, ov in ctx.db.kv_prefix("config:recaps:"):
                    cid = ok.removeprefix("config:recaps:")
                    lines.append(f"- *recaps (<#{cid}>)*: `{inline_code(str(ov))}`")
            return "\n".join(lines)

        if not key:
            return _error("key is required for get/set/reset")
        if key not in known_keys:
            return _error(f"unknown setting '{raw_key}'. valid settings: {', '.join(known_keys)}")
        if action in {"set", "reset"} and key in _CREDENTIAL_DESTINATION_KEYS:
            return _error(
                "that setting decides where owner credentials are sent, so it "
                "can only be changed through `/nugget setup` in the owner account."
            )
        if action == "set" and key in secret_keys:
            return _error(
                "secrets can't be set in chat. "
                f"use `/nugget setup {integrations.secret_setup_target(key)}` instead."
            )

        if key == "recaps" and raw_chan:
            if not channel_id:
                return _error(f"could not resolve channel {raw_chan!r}")
            chan_key = f"config:recaps:{channel_id}"
            if action == "get":
                db_val = ctx.db.kv_get(chan_key)
                return f"recaps for <#{channel_id}>: `{inline_code(str(db_val or '(default)'))}`."
            if action == "reset":
                ctx.db.kv_del(chan_key)
                try:
                    from bot.features import scheduler
                    scheduler._ensure_recap_jobs()
                except Exception:
                    pass
                return f"recaps for <#{channel_id}> reset to default."
            if action == "set":
                if not value:
                    return _error("value is required when setting a config")
                val_norm = "false" if value.lower() in {"off", "false", "no", "disable", "disabled", "0"} else "true"
                ctx.db.kv_set(chan_key, val_norm)
                try:
                    from bot.features import scheduler
                    scheduler._ensure_recap_jobs()
                except Exception:
                    pass
                word = "disabled" if val_norm == "false" else "enabled"
                return f"daily recaps {word} for <#{channel_id}>."

        if action == "get":
            db_val = ctx.db.kv_get(f"config:{key}")
            if key == "ambient_channels":
                source = "default" if db_val is None else f"stored `{inline_code(str(db_val))}`"
                return (
                    f"ambient_channels is {source}; effective: "
                    f"{ambient.describe(ctx.settings, ctx.db)}."
                )
            if key == "ambient_ai":
                if db_val is None:
                    return (
                        "ambient_ai is not set (default on); effective: "
                        f"{ambient.describe(ctx.settings, ctx.db)}."
                    )
            if db_val is None:
                return f"setting *{key}* is not set (using default)."
            if key in secret_keys or key in _CREDENTIAL_DESTINATION_KEYS:
                masked = integrations.mask_secret(db_val)
                return (
                    f"setting *{key}* is currently {masked}. "
                    "the endpoint itself stays out of chat; use `/nugget setup` to inspect it."
                )
            return f"setting *{key}* is currently `{inline_code(str(db_val))}`."

        if action == "reset":
            ctx.db.kv_del(f"config:{key}")
            if key in {"recaps", "recap_channel_id", "recap_private_channel_id"}:
                try:
                    from bot.features import scheduler
                    scheduler._ensure_recap_jobs()
                except Exception:
                    pass
            elif key == "daily_digest":
                try:
                    from bot.features import scheduler
                    scheduler._ensure_digest_job()
                except Exception:
                    pass
            return f"setting *{key}* reset to default."

        if action == "set":
            if not value:
                return _error("value is required when setting a config")

            val_lower = value.lower()
            tool_matches: tuple[str, ...] = ()
            if key == "watched_channel_ids":
                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
                    normalized_val = ""
                elif val_lower in {"all", "*", "everywhere"}:
                    normalized_val = "*"
                else:
                    parts = [part.strip() for part in value.split(",") if part.strip()]
                    ids: list[str] = []
                    for part in parts:
                        match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                        token = (
                            match.group(0).upper()
                            if match
                            else await self._resolve_channel(ctx, part)
                        )
                        if token and token not in ids:
                            ids.append(token)
                    normalized_val = ",".join(ids)
            elif key == "ambient_channels":
                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
                    normalized_val = ""
                elif val_lower in {"all", "*", "everywhere"}:
                    normalized_val = "*"
                else:
                    parts = [part.strip() for part in re.split(r"[,\s]+", value) if part.strip()]
                    ids: list[str] = []
                    for part in parts:
                        match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                        token = (
                            match.group(0).upper()
                            if match
                            else await self._resolve_channel(ctx, part)
                        )
                        if token and token not in ids:
                            ids.append(token)
                    if not ids:
                        return _error(
                            f"could not resolve any channels in '{value}'. "
                            "use channel ids or #names, '*' for everywhere, or 'none'."
                        )
                    normalized_val = ",".join(ids)
            elif key == "ambient_ai":
                if val_lower in {"off", "false", "no", "disable", "disabled", "0"}:
                    normalized_val = "false"
                elif val_lower in {"on", "true", "yes", "enable", "enabled", "1"}:
                    normalized_val = "true"
                else:
                    return _error(
                        "ambient_ai is 'on' or 'off'. to allow only certain channels, "
                        "use ambient_channels with ids, #names, or '*'."
                    )
            elif key == "admin_channel_id":
                if val_lower in {"dm", "dms", "none", "off", "false", "no", "disable", "disabled", "0"}:
                    normalized_val = "dm"
                else:
                    match = re.search(r"[CG][A-Z0-9]{8,}", value, re.IGNORECASE)
                    normalized_val = match.group(0).upper() if match else value.strip("#")
            elif key == "auto_join_channels":
                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
                    normalized_val = ""
                else:
                    parts = [part.strip() for part in re.split(r"[,\s]+", value) if part.strip()]
                    ids: list[str] = []
                    for part in parts:
                        match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                        token = (
                            match.group(0).upper()
                            if match
                            else await self._resolve_channel(ctx, part)
                        )
                        if token and token not in ids:
                            ids.append(token)
                    normalized_val = ",".join(ids)
            elif key in {"ai_provider", "ai_router_provider"}:
                from bot.ai.llm import PROVIDER_AUTO, normalize_provider

                provider = normalize_provider(value)
                if provider == PROVIDER_AUTO and val_lower not in {"auto", "detect"}:
                    return _error(
                        "API style must be 'auto', 'openai', or 'anthropic'."
                    )
                normalized_val = provider
            elif key == "ai_router_model_tools":
                from bot.ai.providers import (
                    fallback_provider,
                    normalize_tool_policy,
                    only_tools_policy,
                )

                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear", "-"}:
                    normalized_val = ""
                elif "=" in value:
                    normalized_val = normalize_tool_policy(value)
                else:
                    # Natural wording ("deepseek 4.1 flash free") => only those
                    # models get tools, everything else is off.
                    provider = fallback_provider(ctx.settings, ctx.db)
                    models = provider.models if provider else ()
                    normalized_val, tool_matches = only_tools_policy(value, models)
                    if not tool_matches:
                        configured = ", ".join(f"`{inline_code(str(model))}`" for model in models) or "none"
                        return _error(
                            f"couldn't match '{value}' to a configured fallback "
                            f"model. configured: {configured}."
                        )
            elif key in {
                "usergroup_id",
                "welcome_ping",
                "weather_location",
                "watch_urls",
                "ai_router_models",
                "ai_jev_fallback_models",
                "tts_style",
                "repo_url",
                "github_username",
            }:
                # Free-text settings: "off" means clear, not the word "false".
                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear", "-"}:
                    normalized_val = ""
                else:
                    normalized_val = value
            elif key in {"recap_channel_id", "recap_private_channel_id"}:
                if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0"}:
                    normalized_val = "none"
                else:
                    resolved = await self._resolve_channel(ctx, value)
                    match = re.search(r"[CG][A-Z0-9]{8,}", value, re.IGNORECASE)
                    normalized_val = resolved or (match.group(0).upper() if match else value.strip("<#>").strip())
            elif val_lower in {"off", "false", "no", "disable", "disabled", "0"}:
                normalized_val = "false"
            elif val_lower in {"on", "true", "yes", "enable", "enabled", "1"}:
                normalized_val = "true"
            else:
                if key == "access_channel_id":
                    match = re.search(r"[CG][A-Z0-9]{8,}", value, re.IGNORECASE)
                    normalized_val = match.group(0).upper() if match else value.strip("#")
                else:
                    normalized_val = value

            ctx.db.kv_set(f"config:{key}", normalized_val)

            if key == "watched_channel_ids":
                if not normalized_val:
                    return "welcomer disabled: the watched channel list is empty."
                if normalized_val == "*":
                    return "welcomer will now greet joins/leaves in every channel the bot is in."
                mentions = ", ".join(f"<#{cid}>" for cid in normalized_val.split(",") if cid)
                return f"welcomer now watches: {mentions}."

            if key == "auto_join_channels":
                if not normalized_val:
                    return "auto-join cleared: i won't join any channels on startup."
                mentions = ", ".join(f"<#{cid}>" for cid in normalized_val.split(",") if cid)
                return f"i'll auto-join: {mentions}."

            if key == "ambient_channels":
                # Picking a whitelist is an explicit yes to ambient replies there.
                if normalized_val:
                    ctx.db.kv_set("config:ambient_ai", "true")
                if not normalized_val:
                    return (
                        "ambient whitelist cleared: no unprompted replies anywhere. "
                        "pings, DMs and threads i'm already in still work."
                    )
                if normalized_val == "*":
                    return "ambient replies enabled everywhere unprompted."
                mentions = ", ".join(
                    f"<#{cid}>" for cid in normalized_val.split(",") if cid
                )
                return f"ambient replies enabled only in: {mentions}."

            if key == "ambient_ai":
                if normalized_val == "false":
                    return (
                        "ambient replies off. i'll only answer pings, name calls, "
                        "DMs and threads i'm already in."
                    )
                return (
                    "ambient replies on: "
                    f"{ambient.describe(ctx.settings, ctx.db)}."
                )

            if key == "ai_router_model_tools" and tool_matches:
                names = ", ".join(f"`{inline_code(str(model))}`" for model in tool_matches)
                return (
                    f"tools now on only for {names}; every other fallback "
                    "model is off. applies to new turns."
                )

            if key in {
                "ai_model",
                "ai_provider",
                "ai_fallback_model",
                "ai_assistant_model",
                "ai_assistant_fast_model",
                "ai_assistant_fast_fallback_model",
                "ai_assistant_fallback_model",
                "ai_code_model",
                "ai_code_fallback_model",
                "ai_router_provider",
                "ai_router_supports_tools",
                "ai_router_model_tools",
            }:
                return f"*{key}* set to `{inline_code(str(normalized_val))}`. it applies to new turns."

            if key == "admin_channel_id":
                if normalized_val == "dm":
                    return "tier 2 access requests will route to admin DMs."
                return f"tier 2 access requests will route to <#{normalized_val}>."

            if key in {"recaps", "recap_channel_id"}:
                if normalized_val in {"false", "none"}:
                    ctx.db.cancel_reminders_by_kind("recap_public")
                    ctx.db.cancel_reminders_by_kind("recap_reminder")
                    return "daily recaps disabled. cancelled any pending recap reminders."
                try:
                    from bot.features import scheduler
                    scheduler._ensure_recap_jobs()
                except Exception:
                    pass
                if key == "recap_channel_id":
                    return f"daily recap channel set to <#{normalized_val}>."
                return "daily recaps enabled."

            if key == "recap_private_channel_id":
                if normalized_val == "none":
                    return "private recap channel disabled."
                return f"private recap channel set to <#{normalized_val}>."

            if key == "daily_digest":
                if normalized_val == "false":
                    ctx.db.cancel_reminders_by_kind("digest")
                    return "daily digest disabled. cancelled pending digest jobs."
                try:
                    from bot.features import scheduler
                    scheduler._ensure_digest_job()
                except Exception:
                    pass
                return "daily digest enabled."

            if key in {"personal_updates", "thread_followups"}:
                # Both schedulers only run at startup and on config changes.
                try:
                    from bot.features import scheduler
                    scheduler._ensure_digest_job()
                    scheduler._ensure_recap_jobs()
                except Exception:
                    pass
                if key == "personal_updates":
                    if normalized_val == "false":
                        return "personal updates off. no digest or recap reminder DMs; public recaps keep running."
                    return "personal updates on. digest and recap reminder DMs are back."
                if normalized_val == "false":
                    return "unprompted thread replies off. i'll only answer when tagged in a thread."
                return "unprompted thread replies on."

            return f"updated *{key}* to `{inline_code(str(normalized_val))}`."

        return _error(f"unknown action '{action}'")

    async def _tool_nugget_command(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """Route natural chat text through the real /nugget subcommands."""
        # This routes setup/config commands, so it follows the owner-only
        # boundary of bot_config rather than the wider admin boundary.
        if not _need_owner_only(ctx):
            return _error("only the owner can run nugget commands")
        raw = str(args.get("command") or "").strip()
        if not raw:
            return _error("command is required")
        raw_confirm = args.get("confirm")
        confirm = (
            bool(getattr(ctx, "approval_token", ""))
            or raw_confirm is True
            or raw_confirm == 1
            or (
                isinstance(raw_confirm, str)
                and raw_confirm.strip().lower() in {"true", "1", "yes"}
            )
        )

        from bot import integrations as feature_integrations
        from bot.features import router as command_router
        from bot.features import setup as setup_feature

        canonical = command_router.normalize_message_command(raw, allow_bare=True)
        if canonical is None:
            return _error(
                f"`{inline_code(str(raw))}` isn't a /nugget command. try `/nugget help` for the list, "
                "or answer the question directly if this wasn't a command."
            )
        if not canonical:
            return _error("command is required")

        head, _, rest = canonical.partition(" ")
        head = head.lower()
        rest = rest.strip()

        if head in {"ask", "summarize", "summary"}:
            return _error(
                "that command would start another AI turn from inside this one. "
                "just answer directly instead."
            )

        # ---- setup: prefer a guided chat over a modal --------------------
        if head in {"setup", "connect", "integrations"}:
            action = rest.partition(" ")[0].strip().lower()
            extra = rest.partition(" ")[2].strip().lower()
            area = setup_feature.chat_setup_area(action) if action else None
            if area:
                if not ctx.is_dm:
                    return _error(
                        "setup is private. don't ask those questions in a channel: "
                        "tell them to dm you and start it there. nothing changed."
                    )
                script = setup_feature.chat_setup_script(area)
                if script:
                    return script
            if action in {"", "panel", "home", "help", "?"}:
                return await self._tool_integration_setup({"action": "panel"}, ctx)
            if action == "status":
                return await self._tool_integration_setup({"action": "status"}, ctx)
            if action == "disconnect":
                if not confirm:
                    return _error(
                        "disconnecting removes stored credentials. ask the owner "
                        "first, then call again with confirm=true."
                    )
                return await self._tool_integration_setup(
                    {"action": "disconnect", "integration": extra or "all"}, ctx
                )
            if action in feature_integrations.SETUP_AREAS:
                return await self._tool_integration_setup(
                    {"action": "panel", "integration": action}, ctx
                )
            areas = ", ".join(sorted(feature_integrations.SETUP_AREAS))
            return _error(f"unknown setup area. try one of: {areas}.")

        destructive = (
            head == "forget"
            or head == "pollclose"
            or (head == "end" and "burn" in rest.lower())
            or (head == "chat" and rest.lower().startswith("close"))
        )
        if destructive and not confirm:
            return _error(
                "that one is destructive. ask the owner to confirm in one line, "
                "then call again with confirm=true only after they say yes."
            )

        from bot.features.dm_chats import bot_dm

        # Keep the answer and the command's own posts in the same identity you
        # are talking to: Boi in a Boi DM, the bot app everywhere else.
        client = ctx.client or ctx.bot_client
        channel = ctx.channel_id or ctx.user_id
        private_heads = {
            "secret",
            "end",
            "chat",
            "chats",
            "newchat",
            "config",
            "settings",
            "imageaccess",
            "images",
            "access",
            "accesspanel",
            "panel",
            "pending",
        }
        if not ctx.is_dm and head in private_heads:
            # private commands belong in the bot's DM, never a public channel
            channel = await bot_dm(client, ctx.user_id, channel)

        ran, ran_text = await command_router.run_command_text(
            canonical,
            client=client,
            user_id=ctx.user_id,
            channel_id=channel,
            thread_ts=ctx.thread_ts,
            allow_bare=True,
        )
        if not ran:
            return _error(f"couldn't run `/nugget {canonical}`")
        return (
            f"ran `/nugget {ran_text}`. it posted its own message, so don't repeat "
            "or paraphrase it. if it already said everything, reply with exactly "
            "[NO_REPLY]. otherwise one short line."
        )

    async def _tool_system_diagnostics(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can inspect system diagnostics")
        info = collect_system_diagnostics(self.settings, ctx.db, runtime.started_at)
        return format_system_diagnostics(info)

    async def _tool_manage_tasks(self, args: dict[str, Any], ctx: ToolContext) -> str:
        action = str(args.get("action") or "list").lower().strip()
        user_id = ctx.user_id

        if action == "add":
            title = str(args.get("title") or "").strip()
            if not title:
                return _error("task title is required")
            task_id = ctx.db.add_task(user_id, title)
            if not task_id:
                return _error("your task list is full (200 pending). complete or remove some first.")
            return f":white_check_mark: added task `#{task_id}`: {escape_mrkdwn(title)}"

        if action == "list":
            show_all = bool(args.get("show_all", False))
            tasks = ctx.db.list_tasks(user_id, show_all=show_all)
            if not tasks:
                return "you don't have any pending tasks! :tada:" if not show_all else "no tasks recorded."
            lines = [f"*your tasks ({'all' if show_all else 'pending'}):*"]
            for t in tasks:
                box = ":white_check_mark:" if t["done"] else ":white_square:"
                title = escape_mrkdwn(str(t["title"]))
                title = f"~{title}~" if t["done"] else title
                lines.append(f"{box} `#{t['id']}` {title}")
            return "\n".join(lines)

        if action == "complete":
            try:
                task_id = _int_arg(args, "task_id", 0, 0, 2**31 - 1)
            except (ValueError, TypeError):
                task_id = 0
            if not task_id:
                return _error("task_id is required")
            ok = ctx.db.complete_task(task_id, user_id)
            return f":white_check_mark: completed task `#{task_id}`" if ok else f"task `#{task_id}` not found"

        if action == "uncomplete":
            try:
                task_id = _int_arg(args, "task_id", 0, 0, 2**31 - 1)
            except (ValueError, TypeError):
                task_id = 0
            if not task_id:
                return _error("task_id is required")
            ok = ctx.db.uncomplete_task(task_id, user_id)
            return f":white_square: reopened task `#{task_id}`" if ok else f"task `#{task_id}` not found"

        if action == "delete":
            try:
                task_id = _int_arg(args, "task_id", 0, 0, 2**31 - 1)
            except (ValueError, TypeError):
                task_id = 0
            if not task_id:
                return _error("task_id is required")
            ok = ctx.db.delete_task(task_id, user_id)
            return f":wastebasket: deleted task `#{task_id}`" if ok else f"task `#{task_id}` not found"

        if action == "clear_completed":
            count = ctx.db.clear_completed_tasks(user_id)
            return f":wastebasket: cleared {count} completed task(s)."

        return _error(f"unknown task action: {action}")

    async def _tool_api_request(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("call connected APIs")
        if not ctx.is_dm:
            return _error("api_request is only permitted in direct messages")
        service = str(args.get("service") or "").lower().strip()
        preset = api_service(service)
        if preset is None:
            return _error(f"unknown service: {service}")
        token = api_token(ctx.db, ctx.settings, service)
        if not token:
            return _error(
                f"{preset['label']} isn't connected. use `/nugget setup apis` to add a token."
            )
        method = str(args.get("method") or "GET").upper().strip()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            return _error("method must be GET, POST, PUT, PATCH or DELETE")
        path = str(args.get("path") or "").strip()
        if (
            len(path) > 2000
            or not path.startswith("/")
            or path.startswith("//")
            or "://" in path
            or ".." in path
            or any(ch in path for ch in ("\r", "\n"))
        ):
            return _error("path must be a relative API path starting with '/'")
        raw_query = args.get("query") or {}
        if not isinstance(raw_query, dict):
            return _error("query must be an object of key/value pairs")
        query = {str(k): v for k, v in raw_query.items() if v is not None}
        if len(json.dumps(query, default=str)) > 20_000:
            return _error("query is too large")
        body = args.get("body")
        if body is not None and not isinstance(body, (dict, list)):
            return _error("body must be a JSON object or array")
        if body is not None and len(json.dumps(body, default=str)) > MAX_API_BODY_BYTES:
            return _error(f"body is too large (max {MAX_API_BODY_BYTES} bytes)")

        if method != "GET" and not bool(args.get("confirm", False)):
            return _json(
                {
                    "preview": {
                        "service": preset["label"],
                        "method": method,
                        "path": path,
                        "query": query or None,
                        "body": json.dumps(body, default=str)[:1500] if body is not None else None,
                    },
                    "hint": (
                        f"this changes data on {preset['label']}. tell the user exactly what "
                        "you are about to do and get their yes, then call again with confirm=true"
                    ),
                }
            )

        url = f"{str(preset['base']).rstrip('/')}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "chicen-nugget-bot",
            **auth_headers(service, token),
        }
        try:
            # stream and cap while reading: a non-streaming request would
            # buffer the whole body before the size check below
            async with httpx.AsyncClient(timeout=20.0) as http, http.stream(
                method,
                url,
                params=query or None,
                json=body if method != "GET" else None,
                headers=headers,
            ) as response:
                    status = response.status_code
                    ok = response.is_success
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_API_RESPONSE_BYTES:
                            return _error(
                                f"{preset['label']} response is too large "
                                f"(max {MAX_API_RESPONSE_BYTES} bytes)"
                            )
                    content = bytes(buf)
        except Exception as exc:  # noqa: BLE001
            return _error(f"{preset['label']} request failed: {redact_error(str(exc), 160)}")

        try:
            parsed = json.loads(content.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = content.decode("utf-8", errors="replace")[:MAX_TOOL_RESULT]
        return _json(
            {
                "service": preset["label"],
                "status": status,
                "ok": ok,
                "body": parsed,
            }
        )

    def _browser_for(self, ctx: ToolContext) -> BrowserManager | None:
        if not bool(getattr(ctx.settings, "browser_enabled", True)):
            return None
        if self._browser_manager is None:
            root = getattr(ctx.settings, "browser_dir", None) or (
                Path(ctx.settings.data_dir) / "browser"
            )
            self._browser_manager = BrowserManager(
                Path(root),
                headless=bool(getattr(ctx.settings, "browser_headless", True)),
                timeout=int(getattr(ctx.settings, "browser_timeout", 30) or 30),
                max_sessions=int(
                    getattr(ctx.settings, "browser_max_sessions", 2) or 2
                ),
                idle_timeout=int(
                    getattr(ctx.settings, "browser_idle_timeout", 900) or 900
                ),
            )
        return self._browser_manager

    async def _tool_browser(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner(ctx):
            return _error("only the owner/admin can use the browser")
        if not ctx.is_dm:
            return _error("browser is only permitted in direct messages")
        manager = self._browser_for(ctx)
        if manager is None:
            return _error("browser automation is disabled (BROWSER_ENABLED=false)")
        action = str(args.get("action") or "").lower().strip()
        session_key = f"{ctx.channel_id or 'dm'}:{ctx.thread_ts or 'root'}"

        try:
            if action == "open":
                url = str(args.get("url") or "").strip()
                if not url:
                    return _error("url is required for action='open'")
                return _json(await manager.open(session_key, url))
            if action == "close":
                return await manager.close(session_key)
            if not manager.has_session(session_key):
                return _error("no browser page is open. use action='open' first.")

            if action == "read":
                return _json(await manager.read(session_key))
            if action == "screenshot":
                data = await manager.screenshot(
                    session_key, full_page=bool(args.get("full_page", False))
                )
                filename = f"browser-{int(time.time())}.png"
                try:
                    await ctx.client.files_upload_v2(
                        channel=ctx.channel_id,
                        thread_ts=ctx.thread_ts,
                        file=data,
                        filename=filename,
                        initial_comment=":camera: browser screenshot",
                    )
                except Exception as exc:  # noqa: BLE001
                    return _error(f"couldn't upload the screenshot: {redact_error(str(exc), 160)}")
                return f"uploaded {filename}"
            if action == "click":
                selector = str(args.get("selector") or "").strip()
                if not selector:
                    return _error("selector is required for action='click'")
                return _json(await manager.click(session_key, selector))
            if action == "fill":
                selector = str(args.get("selector") or "").strip()
                text = str(args.get("text") or "")
                if not selector:
                    return _error("selector is required for action='fill'")
                return _json(await manager.fill(session_key, selector, text))
            if action == "press":
                key_name = str(args.get("key") or "").strip()
                if not key_name:
                    return _error("key is required for action='press'")
                return _json(await manager.press(session_key, key_name))
            if action == "wait":
                selector = str(args.get("selector") or "").strip()
                if not selector:
                    return _error("selector is required for action='wait'")
                return _json(await manager.wait_for(session_key, selector))
            if action == "back":
                return _json(await manager.back(session_key))
            if action == "forward":
                return _json(await manager.forward(session_key))
            if action == "reload":
                return _json(await manager.reload(session_key))
            return _error(f"unknown action: {action}")
        except BrowserError as exc:
            return _error(str(exc))
        except Exception as exc:  # noqa: BLE001
            return _error(f"browser failed: {redact_error(str(exc), 160)}")

    async def _tool_daily_briefing(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_private(ctx):
            return _private_denied("build a personal briefing")
        try:
            days = _int_arg(args, "days", 1, 1, 7)
        except (TypeError, ValueError):
            days = 1
        include = args.get("include")
        wanted = (
            {str(item).lower().strip() for item in include if str(item).strip()}
            if isinstance(include, list)
            else None
        )

        def wants(section: str) -> bool:
            return wanted is None or section in wanted

        tz = tzinfo()
        sections: dict[str, Any] = {}

        if wants("tasks"):
            tasks = ctx.db.list_tasks(ctx.user_id, limit=10)
            sections["tasks"] = [
                {"id": task["id"], "title": task["title"]} for task in tasks
            ]

        if wants("reminders"):
            reminders = []
            for reminder in ctx.db.list_reminders(ctx.user_id)[:10]:
                try:
                    when = datetime.fromtimestamp(float(reminder["next_run"]), tz)
                except (TypeError, ValueError, OSError):
                    when = None
                reminders.append(
                    {
                        "id": reminder["id"],
                        "text": reminder["text"],
                        "next_run": when.isoformat() if when else reminder.get("next_run"),
                        "recurrence": reminder.get("recurrence"),
                    }
                )
            sections["reminders"] = reminders

        google = integrations.google_credentials(ctx.db, ctx.settings)
        google_ready = bool(google["access_token"] or google["refresh_token"])

        if wants("calendar"):
            if not google_ready:
                sections["calendar"] = "not connected"
            else:
                result = await self._tool_google_calendar(
                    {"action": "list", "days": days}, ctx
                )
                sections["calendar"] = _tool_json(result) or result

        if wants("email"):
            if google_ready:
                result = await self._tool_gmail({"action": "list", "limit": 5}, ctx)
                sections["email"] = _tool_json(result) or result
            else:
                imap = integrations.imap_config(ctx.db, ctx.settings)
                if imap["host"] and imap["user"] and imap["password"]:
                    sections["email"] = await self._tool_check_emails(
                        {"action": "unread", "limit": 5}, ctx
                    )
                else:
                    sections["email"] = "not connected"

        if wants("github"):
            github = integrations.github_config(ctx.db, ctx.settings)
            if github["token"]:
                result = await self._tool_github_info({"action": "notifications"}, ctx)
                sections["github"] = _tool_json(result) or result
            else:
                sections["github"] = "no token connected"

        if wants("weather"):
            location = (
                (ctx.db.kv_get("config:weather_location") if ctx.db else None)
                or ctx.settings.weather_default_location
                or ""
            )
            if isinstance(location, str) and location:
                sections["weather"] = await self._tool_get_weather(
                    {"location": location, "days": 1}, ctx
                )

        return _json(
            {
                "now": format_now(ctx.settings),
                "window_days": days,
                "sections": sections,
            }
        )

    async def _tool_integration_setup(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if not _need_owner_only(ctx):
            return _error("only the owner can change integration setup")
        action = str(args.get("action") or "panel").lower().strip()
        integration = str(args.get("integration") or "").strip().lower()

        if action == "status":
            return integrations.setup_status_text(
                ctx.db,
                ctx.settings,
                owner_posting=runtime.owner_client is not None,
                assistant_identity=runtime.user_client is not None,
            )

        if action == "disconnect":
            names_set = {name for name, _ in integrations.SETUP_INTEGRATIONS}
            if integration not in names_set and integration != "all":
                return _error("integration must be google, mac, github, email, apis, slack, or all")
            targets = (
                [name for name, _ in integrations.SETUP_INTEGRATIONS]
                if integration == "all"
                else [integration]
            )
            for name in targets:
                if name == "apis":
                    for service in API_SERVICES:
                        save_api_token(ctx.db, service, "")
                else:
                    integrations.clear_integration(ctx.db, name)
                if name == "slack":
                    deactivate_owner_posting()
            names = ", ".join(name for name in targets)
            return f"disconnected: {names}. environment defaults may still apply after a restart."

        if action != "panel":
            return _error("action must be panel, status, or disconnect")

        if integration and integration not in integrations.SETUP_AREAS:
            areas = ", ".join(name for name, _ in integrations.SETUP_INTEGRATIONS)
            return _error(
                f"integration must be {areas}, ai, voice, images, welcome, fallback, watchers, storage, channels, or all"
            )
        blocks = integrations.setup_panel_blocks(integration or None)
        result = await post(
            ctx.client,
            ctx.user_id,
            "integration setup",
            blocks=blocks,
        )
        if not result:
            return _error("couldn't send the setup panel DM. check my DM permissions.")
        return (
            f"sent the {integration or 'all'} setup panel to your DMs. "
            "tap a button to open the secret form."
        )

    # ---------------------------------------------------------------- helpers
    async def _resolve_channel(
        self, ctx: ToolContext, value: str, *, include_archived: bool = False
    ) -> str | None:
        value = value.strip()
        if value.lower() in {"here", "this", "current"}:
            return ctx.channel_id
        m = re.match(r"^<#?([CGD][A-Za-z0-9_\-]+)(?:\|[^>]+)?>$", value)
        if m:
            return m.group(1).upper()
        channel_id = extract_id(value, "#")
        if channel_id:
            return channel_id
        if value and value[0] in {"C", "G", "D"} and re.match(r"^[CGD][A-Za-z0-9_\-]+$", value):
            return value.upper()
        needle = value.lstrip("#").lower()
        clients = []
        for candidate in (ctx.bot_client, ctx.client, ctx.user_client):
            if candidate is not None and candidate not in clients:
                clients.append(candidate)
        for client in clients:
            if include_archived:
                try:
                    cursor = None
                    while True:
                        response = await client.conversations_list(
                            types="public_channel,private_channel",
                            exclude_archived=False,
                            limit=200,
                            cursor=cursor,
                        )
                        for channel in response.get("channels") or []:
                            if str(channel.get("name", "")).lower() == needle:
                                return channel.get("id")
                        cursor = (response.get("response_metadata") or {}).get(
                            "next_cursor"
                        )
                        if not cursor:
                            break
                    continue
                except Exception:
                    logger.debug(
                        "could not list archived channels for resolution",
                        exc_info=True,
                    )
                    continue
            try:
                channels = await all_channels(client)
            except Exception:
                logger.debug("could not list channels for resolution", exc_info=True)
                continue
            for channel in channels:
                if str(channel.get("name", "")).lower() == needle:
                    return channel.get("id")
        return None

    async def _is_private_host(self, hostname: str) -> bool:
        return await is_private_host(hostname)


def format_now(settings: Settings) -> str:
    return datetime.now(tzinfo()).strftime("%A %d %B %Y, %H:%M %Z")


__all__ = ["ToolContext", "Toolbox", "format_now", "format_when", "get_user_memory_prompt"]
