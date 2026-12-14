"""Slack canvas reads and writes, with friendly scope failures.

Reading uses ``files.info`` plus the private download URL, which works with the
``files:read`` scope already on the app. Creating and editing need Slack's
canvas scopes; when they are missing the caller gets a sentence it can show a
person instead of a raw API error.
"""

from __future__ import annotations

import json
import logging
import re
from html.parser import HTMLParser
from typing import Any

import httpx
from slack_sdk.errors import SlackApiError

from bot.slack_api import _download_capped, error_code, is_slack_file_url
from bot.utils.text import disarm_broadcasts, disarm_mentions, inline_code, redact_error

logger = logging.getLogger(__name__)

MAX_CANVAS_BYTES = 2_000_000
# Slack's canvas document payload rejects very large markdown; clamp before sending.
MAX_CANVAS_MARKDOWN = 500_000
_EMOJI = re.compile(r":[a-z0-9_+\-]+:")


class CanvasError(RuntimeError):
    """A canvas operation failed in a way worth showing to a person."""


def _friendly(exc: Exception) -> str:
    code = error_code(exc)
    if "missing_scope" in code or "not_allowed_token_type" in code:
        return (
            "this workspace has not granted the canvas scopes yet. add "
            "`canvases:read` and `canvases:write` to the app, reinstall it, then try again."
        )
    if "canvas_not_found" in code or "file_not_found" in code:
        return "that canvas was not found, or the bot cannot see it."
    if "channel_canvas_already_exists" in code:
        return "that channel already has a canvas. edit the existing one instead."
    return f"Slack returned `{inline_code(str(code))}`."


def _clean(text: str) -> str:
    return " ".join(_EMOJI.sub("", text or "").split())


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip += 1
        elif tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "svg"} and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def canvas_text(html: str) -> str:
    parser = _Text()
    try:
        parser.feed(html or "")
    except Exception:  # noqa: BLE001 - a malformed canvas is still readable
        return _clean(html or "")
    return "\n".join(
        line.strip() for line in "".join(parser.parts).splitlines() if line.strip()
    )


class _FaqParser(HTMLParser):
    """Pull question/answer pairs out of a canvas HTML export.

    Two layouts are understood, and can be mixed:

    - a top-level bullet is the question, and nested bullets are the answer;
    - a heading is the question, and paragraphs/bullets until the next heading
      are the answer.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entries: list[dict[str, str]] = []
        self.ul_depth = 0
        self.li_stack: list[dict[str, Any]] = []
        self.question: dict[str, Any] | None = None
        self.heading_text: list[str] | None = None
        self.heading_id = ""
        self.block: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"h1", "h2", "h3"}:
            self._finish_question()
            self.heading_text = []
            self.heading_id = str(attrs.get("id") or "")
        elif tag == "ul":
            self.ul_depth += 1
        elif tag == "li":
            top = self.ul_depth <= 1
            if top:
                self._finish_question()
                self.question = {
                    "id": str(attrs.get("id") or ""),
                    "question": "",
                    "answer": [],
                }
            self.li_stack.append(
                {"id": str(attrs.get("id") or ""), "text": [], "top": top}
            )
        elif tag in {"p", "td", "th"} and self.block is None and not self.li_stack:
            self.block = []

    def handle_endtag(self, tag):
        if tag in {"h1", "h2", "h3"} and self.heading_text is not None:
            text = _clean("".join(self.heading_text))
            self.heading_text = None
            if text:
                self._finish_question()
                self.question = {"id": self.heading_id, "question": text, "answer": []}
        elif tag in {"p", "td", "th"} and self.block is not None:
            text = _clean("".join(self.block))
            self.block = None
            if text and self.question is not None:
                self.question["answer"].append(text)
        elif tag == "ul":
            self.ul_depth = max(0, self.ul_depth - 1)
            if self.ul_depth == 0:
                self._finish_question()
        elif tag == "li" and self.li_stack:
            item = self.li_stack.pop()
            text = _clean("".join(item.get("text") or []))
            if item.get("top"):
                if self.question is not None and text:
                    self.question["question"] = text
            elif text and self.question is not None:
                self.question["answer"].append(f"- {text}")

    def handle_data(self, data):
        if self.heading_text is not None:
            self.heading_text.append(data)
        elif self.li_stack:
            self.li_stack[-1]["text"].append(data)
        elif self.block is not None:
            self.block.append(data)

    def _finish_question(self):
        if self.question is None:
            return
        answer = "\n".join(self.question.get("answer") or []).strip()
        question = self.question.get("question") or ""
        if question and answer:
            self.entries.append(
                {
                    "question": question,
                    "answer": answer,
                    "section_id": str(self.question.get("id") or ""),
                }
            )
        self.question = None


def parse_faq_html(html: str) -> list[dict[str, str]]:
    parser = _FaqParser()
    try:
        parser.feed(html or "")
    except Exception:  # noqa: BLE001 - return whatever was parsed
        logger.debug("faq parser stopped early", exc_info=True)
    parser._finish_question()
    return parser.entries


async def read_canvas(
    client: Any, canvas_id: str, *, token: str
) -> dict[str, str]:
    """Read a canvas as HTML and plain text."""
    try:
        info = await client.files_info(file=canvas_id)
    except SlackApiError as exc:
        raise CanvasError(_friendly(exc)) from exc
    file = info.get("file") or {}
    url = file.get("url_private_download") or file.get("url_private") or ""
    if not url:
        raise CanvasError("that file does not expose a download URL, so it is not a canvas I can read.")
    if not is_slack_file_url(url):
        raise CanvasError("Slack returned a canvas URL outside its own file hosts; refusing to fetch it.")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as http:
            status, body, _headers = await _download_capped(
                http, url, MAX_CANVAS_BYTES, {"Authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as exc:
        raise CanvasError(f"could not fetch the canvas: {redact_error(str(exc), 160)}") from exc
    if status != 200:
        raise CanvasError(f"could not fetch the canvas (HTTP {status}).")
    if body is None:
        raise CanvasError("that canvas is too large to read in one go.")
    html = body.decode("utf-8", errors="replace")
    return {
        "id": canvas_id,
        "title": str(file.get("title") or ""),
        "html": html,
        "text": canvas_text(html),
    }


async def create_canvas(
    client: Any,
    *,
    title: str | None,
    markdown: str | None,
    mode: str = "standalone",
    channel_id: str | None = None,
) -> dict[str, str]:
    payload: dict[str, Any] = {}
    if title:
        payload["title"] = title[:255]
    if markdown:
        # Slack rejects oversized canvas documents; clamp instead of failing.
        # Canvas markdown renders mentions, so broadcast pings are disarmed.
        body = markdown if len(markdown) <= MAX_CANVAS_MARKDOWN else markdown[: MAX_CANVAS_MARKDOWN - 1] + "…"
        payload["document_content"] = {
            "type": "markdown",
            "markdown": disarm_mentions(disarm_broadcasts(body)),
        }
    try:
        if mode == "channel":
            if not channel_id:
                raise CanvasError("a channel is required to create a channel canvas.")
            response = await client.conversations_canvases_create(
                channel_id=channel_id, **payload
            )
        else:
            if channel_id:
                payload["channel_id"] = channel_id
            response = await client.canvases_create(**payload)
    except SlackApiError as exc:
        raise CanvasError(_friendly(exc)) from exc
    canvas_id = response.get("canvas_id")
    if not canvas_id:
        raise CanvasError("Slack created the canvas without returning an id.")
    return {"id": str(canvas_id), "mode": mode, "channel_id": channel_id or ""}


def _disarm_changes(value: Any) -> Any:
    """Disarm broadcast mentions inside canvas change payloads (model text)."""
    if isinstance(value, dict):
        return {
            key: (
                disarm_mentions(disarm_broadcasts(str(item)))
                if key == "markdown"
                else _disarm_changes(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_disarm_changes(item) for item in value]
    return value


async def edit_canvas(client: Any, canvas_id: str, changes: list[dict[str, Any]]) -> None:
    changes = _disarm_changes(changes)
    if len(json.dumps(changes, ensure_ascii=False)) > MAX_CANVAS_MARKDOWN:
        raise CanvasError("canvas changes are too large to send")
    try:
        await client.canvases_edit(canvas_id=canvas_id, changes=changes)
    except SlackApiError as exc:
        raise CanvasError(_friendly(exc)) from exc


async def lookup_sections(
    client: Any, canvas_id: str, criteria: dict[str, Any]
) -> list[dict[str, Any]]:
    try:
        response = await client.canvases_sections_lookup(
            canvas_id=canvas_id, criteria=criteria
        )
    except SlackApiError as exc:
        raise CanvasError(_friendly(exc)) from exc
    return list(response.get("sections") or [])


async def list_canvases(
    client: Any, *, channel_id: str | None = None, limit: int = 30
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": max(1, min(100, limit))}
    if channel_id:
        params["channel"] = channel_id
    try:
        response = await client.files_list(types="canvas", **params)
    except SlackApiError:
        try:
            response = await client.files_list(types="all", **params)
        except SlackApiError as exc:
            raise CanvasError(_friendly(exc)) from exc
    files = list(response.get("files") or [])
    return [
        {
            "id": str(item.get("id") or ""),
            "title": str(item.get("title") or ""),
            "filetype": str(item.get("filetype") or ""),
            "updated": item.get("updated"),
            "channels": item.get("channels") or [],
        }
        for item in files
        if str(item.get("filetype") or "") in {"canvas", "quip"}
        or str(item.get("type") or "") == "canvas"
    ]


__all__ = [
    "CanvasError",
    "canvas_text",
    "create_canvas",
    "edit_canvas",
    "list_canvases",
    "lookup_sections",
    "parse_faq_html",
    "read_canvas",
]
