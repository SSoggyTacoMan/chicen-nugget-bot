from __future__ import annotations

import re
from urllib.parse import urlparse

MAX_SLACK_TEXT = 3900
# A short reply should arrive as one message even when it has paragraphs.
# Long replies can still be split, but not into a wall of consecutive posts.
SOFT_SPLIT_CHARS = 700
# A single custom/standard emoji shortcode, e.g. :sk: or :partyparrot:.
_EMOJI_CODE_RE = re.compile(r"^:[a-zA-Z0-9_+\-']+:$")


def chunk_text(text: str, limit: int = MAX_SLACK_TEXT) -> list[str]:
    """Split a reply into Slack-sized messages without cutting words if possible."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        # Never cut inside an inline code span: a mention that format_mrkdwn
        # intentionally leaves inside `...` must not end up in the plain prose
        # of another chunk and ping.
        if remaining[:cut].count("`") % 2 == 1:
            closing = remaining.find("`", cut)
            opening = remaining.rfind("`", 0, cut)
            if closing != -1 and closing - cut <= limit // 2:
                cut = closing + 1
            elif opening > limit // 2:
                cut = opening
        # No rstrip/lstrip here: dropping the separator at the cut would merge
        # words if chunks are ever rejoined ("word" + "word" -> "wordword").
        # Trailing whitespace in a posted message is harmless.
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return chunks


def chat_chunks(
    text: str,
    *,
    max_fragments: int = 2,
    limit: int = MAX_SLACK_TEXT,
    soft_limit: int = SOFT_SPLIT_CHARS,
) -> list[str]:
    """Split a reply into human-sized chat fragments.

    Paragraphs become separate messages, but only for replies longer than
    ``soft_limit``. Short multi-paragraph answers stay in one message, because
    four consecutive posts read like a status report. Code fences stay together
    and long paragraphs still go through chunk_text, so nothing is dropped.
    """
    text = (text or "").strip()
    if not text:
        return []
    if soft_limit > 0 and len(text) <= soft_limit:
        return chunk_text(text, limit)
    max_fragments = max(1, int(max_fragments))
    paragraphs: list[str] = []
    current: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        if not stripped and not in_fence:
            if current:
                paragraphs.append("\n".join(current).strip())
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append("\n".join(current).strip())
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        return []
    if len(paragraphs) > max_fragments:
        head = paragraphs[: max_fragments - 1]
        tail = "\n\n".join(paragraphs[max_fragments - 1 :])
        paragraphs = head + [tail]
    chunks: list[str] = []
    for paragraph in paragraphs:
        chunks.extend(chunk_text(paragraph, limit))
    return chunks


_SECRETISH = re.compile(
    r"(?:sk|pk|rk|xox[a-z]|ghp|gho|hcai)[-_][A-Za-z0-9_-]{8,}"
    r"|Bearer\s+\S+"
    r"|[A-Za-z0-9_-]{32,}",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Remove anything key-shaped (tokens, bearer headers, long ids) from text."""
    return _SECRETISH.sub("[redacted]", str(text or ""))


def redact_error(text: str, limit: int = 200) -> str:
    """One short line of an error, with anything key-shaped removed.

    Provider/tool errors sometimes echo the request (URL, headers, a key
    prefix), so this runs before an error reaches Slack or the log.
    """
    line = " ".join(str(text or "").split()).replace("`", "'")
    line = redact_secrets(line)
    return line if len(line) <= limit else line[: limit - 1] + "…"


def strip_mentions(text: str) -> str:
    return re.sub(r"<@[^>]+>", "", text or "").strip()


def incoming_text(
    text: str,
    *,
    bot_user_id: str = "",
    assistant_user_id: str = "",
    bot_name: str = "nugget",
    assistant_name: str = "boi",
) -> str:
    """Keep mentions readable instead of deleting them.

    Slack sends mentions as ``<@U123>``. Stripping every one of them turns
    "i have @boi and @bot" into "i have and", which makes the model think the
    message was cut off. Replace our own identities with names, leave other
    mentions intact so the model can resolve them with lookup_user.
    """
    cleaned = text or ""
    if bot_user_id:
        cleaned = re.sub(
            rf"<@{re.escape(bot_user_id)}(?:\|[^>]+)?>", f"@{bot_name}", cleaned
        )
    if assistant_user_id:
        cleaned = re.sub(
            rf"<@{re.escape(assistant_user_id)}(?:\|[^>]+)?>",
            f"@{assistant_name}",
            cleaned,
        )
    return cleaned.strip()


_SILENCE_RE = re.compile(
    r"(?:^|[.!?,]\s*|\b(?:please|pls|plz)\s+)"
    r"(?:do\s+not|don't|dont)\s+(?:respond|reply|answer)\b"
    r"|\bno\s+response\b"
    r"|\b(?:shut\s+up|stop\s+talking|quit\s+talking|be\s+quiet|can\s+you\s+not)\b"
    r"|\bnobody\s+asked\s+(?:you|u)\b"
    r"|\b(?:stop|quit)\s+(?:replying|responding)\b"
    r"|\b(?:don't|dont)\s+(?:talk|reply)\s+to\s+me\b"
    r"|\bwhy\s+(?:are|r)\s+(?:you|u)\s+(?:replying|responding|talking)\b",
    re.IGNORECASE,
)

# The code of conduct says "if someone asks you to leave them alone, you must
# leave them alone". These phrasings are standing requests, not one-turn ones,
# so the caller records a durable opt-out instead of just skipping this reply.
_STANDING_SILENCE_RE = re.compile(
    r"\bleave\s+me\s+(?:alone|be)\b"
    r"|\b(?:stop|quit)\s+(?:messaging|dm(?:ing)?|pming|contacting|bothering)\s+me\b"
    r"|\b(?:stop|quit)\s+(?:replying|responding)\s+to\s+me\b"
    r"|\b(?:don'?t|do\s+not)\s+(?:ever\s+)?(?:talk|speak|message|dm|reply|respond)\s+to\s+me\b"
    r"|\b(?:i\s+don'?t|i\s+do\s+not)\s+want\s+(?:you\s+)?to\s+(?:talk|reply|respond|message)\b",
    re.IGNORECASE,
)

_COME_BACK_RE = re.compile(
    r"\b(?:unmute|un-mute)\b"
    r"|\byou\s+can\s+talk\s+to\s+me\s+again\b"
    r"|(?:^|[.!?,]\s*|\b(?:ok|okay)\s+)come\s+back\b",
    re.IGNORECASE,
)


def asks_for_silence(text: str) -> bool:
    """True when someone explicitly asks the bot not to reply."""
    return bool(_SILENCE_RE.search(text or ""))


def asks_to_be_left_alone(text: str) -> bool:
    """True for a standing "leave me alone", which should persist."""
    return bool(_STANDING_SILENCE_RE.search(text or ""))


def asks_to_come_back(text: str) -> bool:
    """True when an opted-out person explicitly invites the bot back."""
    return bool(_COME_BACK_RE.search(text or ""))


def is_ignored_message(text: str) -> bool:
    """Manual opt-out: messages starting with ``# `` are never answered."""
    return (text or "").lstrip().startswith("# ")


# Names a message can use to address either identity without an @mention.
_STOP_NAME_RE = re.compile(
    r"^(?:chicen\s+nugget|chicen|nugget|boi)\b[\s,.!?:;-]*",
    re.IGNORECASE,
)
# Filler before the stop word: "hey", "please", "can you", "just" and friends.
_STOP_LEAD_RE = re.compile(
    r"^(?:(?:hey|yo|hi|ok|okay|so|alright|pls|plz|please|just|wait|actually|nah|bruh|bro|dude|lol)\b[\s,.!?:;-]*)+",
    re.IGNORECASE,
)
_STOP_REQUEST_RE = re.compile(r"^(?:(?:can|could)\s+(?:you|u)\b[\s,.!?:;-]*)+", re.IGNORECASE)
# Words allowed after the stop word, so "stop that", "cancel it please" and
# "stahp working" all count while "stop the bot" or "stop by later" do not.
_STOP_TAIL = (
    r"(?:that|this|it|now|already|pls|plz|thanks|thx|thank\s+you|working|"
    r"doing|talking|replying|responding|spamming|posting|there|everything|all|lol|"
    r"immediately|asap|rn|please+)"
)
_STOP_RE = re.compile(
    rf"^(?:stop+|stahp|cancel|halt|abort|enough|nvm|never\s*mind|nevermind|"
    rf"shut\s*up|shush|forget\s+(?:it|that|about\s+it)|leave\s+it|"
    rf"that'?s\s+enough|cut\s+it\s+out)"
    rf"(?:[\s,]+{_STOP_TAIL})*\s*[.!?,~]*$",
    re.IGNORECASE,
)


def stop_request_kind(
    text: str, *, bot_user_id: str = "", assistant_user_id: str = ""
) -> str | None:
    """Classify "chicen stop" / "@bot cancel" / a bare "stop" as a turn-stop ask.

    Returns ``"addressed"`` when the message names one of the bot identities,
    ``"bare"`` when it is nothing but a stop word, and ``None`` when it is not
    a stop request at all. Callers decide whether a bare stop counts in their
    context (yes in DMs and busy threads, no for channel chatter).
    """
    cleaned = text or ""
    addressed = False
    own_ids = {uid for uid in (bot_user_id, assistant_user_id) if uid}

    def _strip_mention(match: re.Match[str]) -> str:
        nonlocal addressed
        if match.group(1) in own_ids:
            addressed = True
            return " "
        return match.group(0)

    cleaned = re.sub(r"<@([^>\s|]+)(?:\|[^>]*)?>", _strip_mention, cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ,.!?:;-")
    if not cleaned:
        return None
    for _ in range(4):
        before = cleaned
        match = _STOP_NAME_RE.match(cleaned)
        if match:
            addressed = True
            cleaned = cleaned[match.end() :].strip(" ,.!?:;-")
        cleaned = _STOP_LEAD_RE.sub("", cleaned).strip(" ,.!?:;-")
        cleaned = _STOP_REQUEST_RE.sub("", cleaned).strip(" ,.!?:;-")
        if cleaned == before:
            break
    if not cleaned or not _STOP_RE.match(cleaned):
        return None
    return "addressed" if addressed else "bare"


def chunk_options(settings: object) -> tuple[int, float]:
    """Read chunk settings safely, including mocked settings in tests."""
    max_fragments = getattr(settings, "chat_chunk_max", 2)
    if not isinstance(max_fragments, int) or max_fragments < 1:
        max_fragments = 2
    delay = getattr(settings, "chat_chunk_delay", 0.0)
    if not isinstance(delay, (int, float)):
        delay = 0.0
    return min(max_fragments, 8), max(0.0, float(delay))


def has_owner_signature(text: str) -> bool:
    """True for messages we posted through the owner's profile.

    Those messages mention the assistant in the footer; without this guard the
    bot and Boi would treat their own attribution as a fresh mention and reply
    to the owner's message.
    """
    return "sent by <@" in (text or "").lower()


def channel_mention(channel_id: str) -> str:
    return f"<#{channel_id}>"


def display_name(user: dict | None) -> str:
    if not user:
        return "someone"
    profile = user.get("profile") or {}
    return (
        profile.get("display_name")
        or user.get("real_name")
        or user.get("name")
        or user.get("id")
        or "someone"
    )


def extract_id(value: str, prefix: str) -> str | None:
    """Pull `U123` / `C123` out of a raw id or `<@U123|name>` / `<#C123|name>`."""
    value = (value or "").strip()
    if not value:
        return None
    p = prefix.upper()
    if p in {"@", "U", "W"}:
        m = re.match(r"^<@?([UW][A-Z0-9]+)(?:\|[^>]+)?>$", value, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        m = re.match(r"^@?([UW][A-Z0-9]{8,14})$", value, re.IGNORECASE)
        if m and re.search(r"\d", m.group(1)):
            return m.group(1).upper()
        return None
    if p in {"#", "C", "G"}:
        m = re.match(r"^<#?([CG][A-Z0-9]+)(?:\|[^>]+)?>$", value, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        m = re.match(r"^#?([CG][A-Z0-9]{8,14})$", value, re.IGNORECASE)
        if m and re.search(r"\d", m.group(1)):
            return m.group(1).upper()
        return None
    match = re.match(rf"^<({prefix}[A-Z0-9]+)(?:\|[^>]+)?>$", value, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    match = re.match(rf"^({prefix}[A-Z0-9]+)$", value, re.IGNORECASE)
    return match.group(1).upper() if match else None


def escape_mrkdwn(text: str) -> str:
    """Escape user-provided text so it can't inject Slack mentions/links."""
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def inline_code(text: str) -> str:
    """Make user text safe inside backticks: escape mrkdwn and defuse backticks,
    so a title like ``x` <@U999>`` can't close the code span and ping someone."""
    return escape_mrkdwn(text).replace("`", "ʼ")


def disarm_broadcasts(text: str) -> str:
    """Disarm Slack broadcast mentions (<!channel>, <!everyone>, <!here>, <!subteam^...>) to prevent unwanted pings."""
    return re.sub(r"<!(channel|everyone|here|subteam\^[A-Z0-9]+)(?:\|[^>]*)?>", r"@\1", text or "")


_SLACK_ENTITY_RE = re.compile(r"<([^<>\n]*)>")
_ENTITY_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")
_BROADCAST_RE = re.compile(
    r"!(channel|everyone|here|subteam\^[A-Z0-9]+)(?:\|[^>]*)?", re.IGNORECASE
)
_KEPT_SCHEMES = {"http", "https", "mailto"}
# Real Slack user/channel mentions the model is allowed to emit in its replies.
# Without this, `<@U123>` came out HTML-escaped (`&lt;@U123&gt;`) and Slack
# rendered the literal text instead of a mention.
_LIVE_MENTION_RE = re.compile(
    r"^(?:@[UW][A-Z0-9]+(?:\|[^<>]*)?|#[CG][A-Z0-9]+(?:\|[^<>]*)?)$"
)


def _disarm_entities(
    text: str, *, keep_links: bool = True, allow_mentions: bool = False
) -> str:
    """Neutralize Slack entities (mentions, broadcasts, odd-scheme links).

    Model output can contain `<@U...>` / `<#C...>` / `<!...>` or
    `<scheme:...>` pasted from a fetched page, and Slack would render those
    as live mentions/links. With ``allow_mentions`` real user and channel
    mentions are kept so the assistant can actually ping people it was asked
    to mention; broadcasts and malformed entities are still disarmed. Web
    links stay intact unless keep_links is off; code spans are protected by
    the caller (they render literally).
    """

    def repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if inner.startswith("!"):
            # same rendering as disarm_broadcasts: a harmless @name, never a ping
            broadcast = _BROADCAST_RE.match(inner)
            if broadcast:
                return "@" + broadcast.group(1)
            return "&lt;" + inner + "&gt;"
        if inner.startswith(("@", "#")):
            if allow_mentions and _LIVE_MENTION_RE.match(inner):
                return match.group(0)
            return "&lt;" + inner + "&gt;"
        scheme = _ENTITY_SCHEME_RE.match(inner)
        if scheme:
            if scheme.group(1).lower() not in _KEPT_SCHEMES:
                return "&lt;" + inner + "&gt;"
            if not keep_links:
                # keep the visible label (or the bare url), drop the link syntax
                label = inner.split("|", 1)[1] if "|" in inner else inner
                return label
        return match.group(0)

    return _SLACK_ENTITY_RE.sub(repl, text)


def disarm_mentions(text: str, *, keep_links: bool = True) -> str:
    """Neutralize Slack mention/link entities in stored or model text.

    `<@U...>` / `<#C...>` become entity-escaped literals, `<!channel>`
    renders as `@channel`; web links are kept unless keep_links is off.
    Code spans are not special here — callers that protect them run this
    per prose token.
    """
    return _disarm_entities(text or "", keep_links=keep_links)


def format_mrkdwn(text: str) -> str:
    """Normalize common Markdown constructs (bold, links, headings, dashes) to Slack mrkdwn.

    Protects fenced code blocks and inline code spans from modification, strips
    unsupported code block language tags, auto-closes dangling code fences,
    keeps real user/channel mentions so replies can ping people, and neutralizes
    broadcast and odd-scheme entities so pasted text cannot ping everyone.
    """
    if not text:
        return ""
    if text.count("```") % 2 == 1:
        text = text + "\n```"
    pattern = r"(```[\s\S]*?```|`[^`\n]*`)"
    tokens = re.split(pattern, text)
    out: list[str] = []
    for i, token in enumerate(tokens):
        if i % 2 == 1:
            if token.startswith("```"):
                token = re.sub(r"^```[a-zA-Z0-9_\-\+\.]*[ \t]*\n", "```\n", token)
            elif _EMOJI_CODE_RE.match(token[1:-1]):
                # Slack renders a shortcode inside inline code as literal text,
                # so an emoji-only span is almost always a mistake.
                token = token[1:-1]
            out.append(token)
            continue
        t = token
        if t.count("`") % 2 == 1:
            t = t + "`"
        t = t.replace(" — ", " - ").replace("—", " - ").replace("–", "-")
        t = re.sub(r"\*\*\*(.+?)\*\*\*", r"*_\1_*", t)
        t = re.sub(r"\*\*(.+?)\*\*", r"*\1*", t)
        t = re.sub(r"~~(.+?)~~", r"~\1~", t)
        t = re.sub(r"\[([^\]\n]+)\]\((https?://[^\)\s]+)\)", r"<\2|\1>", t)
        t = re.sub(r"(?m)^#{1,6}[ \t]+([^\n]+)$", r"*\1*", t)
        t = _disarm_entities(t, allow_mentions=True)
        out.append(t)
    return "".join(out)




_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def check_http_url(
    url: str,
    *,
    https_only: bool = False,
    http_loopback_only: bool = False,
) -> str | None:
    """Return an error message when ``url`` is not a safe plain web URL, else None.

    Only http(s) URLs with a host and no embedded credentials pass, so a
    configured endpoint can never smuggle a ``file:``/``gopher:`` scheme or a
    ``user:pass@host`` login into a request. ``https_only`` rejects plain http
    outright; ``http_loopback_only`` allows plain http on loopback only (the
    Mac bridge and the OAuth loopback redirect run there).
    """
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username
        or parsed.password
    ):
        return "must be a plain http(s) URL without embedded credentials"
    if parsed.scheme == "http":
        if https_only:
            return "must use https"
        if http_loopback_only and host not in _LOOPBACK_HOSTS:
            return "plain http is only allowed for loopback; use https for remote hosts"
    return None


_GIT_SHORTHAND_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REPO_SHELL_META = (";", "&", "|", "`", "$", "\n")


def check_repo_url(url: str) -> str | None:
    """Syntactic check for a cloneable repo URL: ``owner/repo`` or an http(s) URL.

    Mirrors what the clone tool accepts; the private-host check still happens
    at clone time, where DNS is available.
    """
    raw = (url or "").strip()
    if not raw:
        return "repo_url is required"
    if any(ch.isspace() for ch in raw):
        return "must not contain whitespace"
    if raw.startswith("-") or any(ch in raw for ch in _REPO_SHELL_META):
        return "must not start with '-' or contain shell metacharacters"
    if _GIT_SHORTHAND_RE.fullmatch(raw):
        return None
    if check_http_url(raw):
        return "only 'owner/repo' or http(s) repository URLs are allowed"
    return None
