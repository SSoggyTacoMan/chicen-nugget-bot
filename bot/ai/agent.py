from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI
from slack_sdk.web.async_client import AsyncWebClient

from bot import integrations
from bot.ai import images as image_settings
from bot.ai import tts
from bot.ai.budget import Budget, BudgetExceeded, estimate_tokens, utc_day
from bot.ai.gate import SAFETY_CHECK_DOWN, Gate
from bot.ai.llm import (
    PROVIDER_OPENAI,
    ChatClient,
    detect_provider,
    is_hackclub_ai,
    is_transient_error,
    make_chat_client,
    wants_prompt_cache,
    with_prompt_cache,
)
from bot.ai.memory import MemoryIndex
from bot.ai.providers import FallbackProvider, fallback_provider, main_provider
from bot.ai.quota import (
    KIND_DAILY,
    KIND_UNKNOWN,
    KIND_UPSTREAM,
    classify_quota_error,
    clear_cooldown,
    mark_unavailable,
    notice_key,
    outage,
    primary_status,
    prompt_status,
)
from bot.ai.quota_watch import notify_back
from bot.ai.tools import Toolbox, ToolContext, format_now, get_user_memory_prompt
from bot.config import Settings
from bot.db import Database
from bot.identity import assistant_name
from bot.runtime import runtime
from bot.slack_api import channel_info, error_code, post, user_info
from bot.utils.text import display_name, format_mrkdwn, inline_code, redact_error
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "system.md"
OPS_PATH = Path(__file__).resolve().parents[2] / "prompts" / "ops.md"
WORKSPACE_PACK_DIR = Path(__file__).resolve().parents[2] / "prompts" / "workspaces"

# Workspace-specific prompt appendices, keyed by Slack team id. A deployment in
# any other workspace gets the generic fallback, never another team's palette.
WORKSPACE_PACKS = {"T0266FRGM": "hackclub"}

GENERIC_WORKSPACE_EMOJI = (
    "none configured for this workspace. use standard emoji, and check a custom "
    "name with `flaron` before using it."
)


def workspace_emoji_palette(team_id: str = "") -> str:
    """The emoji appendix for a Slack team, or a generic fallback.

    The mapped file lives under ``prompts/workspaces`` so one workspace's
    emoji and in-jokes never leak into another deployment.
    """
    name = WORKSPACE_PACKS.get((team_id or "").strip(), "")
    if not name:
        return GENERIC_WORKSPACE_EMOJI
    path = WORKSPACE_PACK_DIR / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        logger.warning("workspace pack %s is missing, using generic emoji", path)
        return GENERIC_WORKSPACE_EMOJI
    return text or GENERIC_WORKSPACE_EMOJI
PROMPT_DIGEST_KEY = "persona_digest"
MAX_TOOL_ROUNDS = 6
# Owner/admin turns chain research and an action ("find X, then post it"). Six
# rounds ran out before the post, so the forced answer said nothing was sent.
MAX_OWNER_TOOL_ROUNDS = 14
MAX_IDENTICAL_TOOL_CALLS = 2
# Reasoning models spend a small max_tokens entirely on thinking and return no
# text (finish_reason "length"). One retry with this much headroom fixes it.
REASONING_RETRY_TOKENS = 4096
MAX_TOOL_RESULT = 7000

# A smaller fallback model can reject the full prompt (tool schemas, ops manual
# and history) with 413/context-limit. Retrying that model once without tools,
# with only the core prompt and trimmed history, often still answers the turn.
CONTEXT_RETRY_MAX_TOKENS = 1024
CONTEXT_RETRY_RESERVE_TOKENS = 512
CONTEXT_RETRY_MIN_THINK_TOKENS = 2048
_CONTEXT_LIMIT_MARKERS = (
    "context_length_exceeded",
    "context length",
    "context window",
    "maximum context",
    "max context",
    "too many tokens",
    "maximum number of tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
    "reduce the length of the messages",
    "exceeded this model context window limit",
)
_CONTEXT_WINDOW_PATTERNS = (
    r"context window limit[^0-9]{0,24}(\d{3,})",
    r"context (?:window|length)[^0-9]{0,48}(\d{3,})",
    r"maximum (?:context|input|output)[^0-9]{0,48}(\d{3,})",
    r"maximum\s+(?:number\s+of\s+)?tokens?[^0-9]{0,24}(\d{3,})",
    r"limit[^0-9]{0,12}(\d{3,})",
    r"(\d{3,})\s*(?:tokens?\s*)?maximum",
)

# Used when an answer for a public channel contains internals the model should
# not post. Dropping it outright made the bot look like it crashed mid-turn.
PUBLIC_VETO_REPLY = "that one's about my own setup, so not in a public channel."
# Said in the channel after the full answer went to the owner/admin's DM.
PUBLIC_VETO_DM_REPLY = "that's about my own setup, so i sent it to your dms."

# Second chance for an answer the public backstop caught. {matched} is the
# phrase that tripped it.
PUBLIC_REWRITE_NUDGE = (
    "that reply can't be posted: this is a public channel and it describes your "
    "own setup (it said {matched!r}). answer the same question again without "
    "your hosting, keys, credentials, config, logs, database, setup commands or "
    "anything from the owner's accounts. which models you run, how you're built "
    "and general advice about other software are fine. if nothing is left to say, "
    "reply exactly [NO_REPLY]."
)

# Appended when a turn runs out of tool rounds (or repeats itself). Without it
# the model used to send "i got stuck in a tool loop" to the user instead of
# answering from the tool results it already had.
FORCE_ANSWER_NUDGE = (
    "you are out of tool calls for this turn. answer now in one or two short lines "
    "using what the tools already returned. if a tool returned nothing, say that "
    "plainly. never mention tool names, never write '(calls ...)', and never offer "
    "to run it again."
)

# Some models write "(calls search_slack ...)" as prose instead of making the
# tool call. Feeding that back makes the next round call the real tool.
PSEUDO_TOOL_NUDGE = (
    "you wrote about calling a tool, waiting on one, or rerunning it instead of "
    "using it. a tool call blocks until it returns, so there is no pending result. "
    "do not narrate tools and do not show their names. make the real tool call now, "
    "or answer in one line with what you already know (including 'nothing matched')."
)

NO_REPLY = "[NO_REPLY]"
_NO_REPLY_WRAPPERS = " \t\r\n`*_~'\".!"
# The token alone, or followed by a reason set off from it. "[NO_REPLY] means
# ..." is someone being told about the token, so it goes out.
_NO_REPLY_LEAD_RE = re.compile(r"(?i)\[NO_REPLY\][`*_'\".!]*[ \t]*(?:$|[\n(\[:,\u2013\u2014-])")
_NO_REPLY_LINE_RE = re.compile(r"(?im)^[ \t`*_]*\[NO_REPLY\][ \t`*_.]*$\n?")


def normalize_no_reply(answer: str) -> str:
    """Turn every near-miss of the silence token into the exact token.

    Models add backticks, a full stop or a reason after it. Every caller
    compares against the bare token, so a near miss was posted to the channel.
    """
    text = (answer or "").strip()
    bare = text.strip(_NO_REPLY_WRAPPERS).upper()
    if bare in {"[NO_REPLY]", "NO_REPLY"} or _NO_REPLY_LEAD_RE.match(text.lstrip("`*_ ")):
        return NO_REPLY
    return _NO_REPLY_LINE_RE.sub("", text).strip()


# Standard emoji nugget may react with in any workspace. Custom names come from
# the workspace pack, so a reaction can only be one somebody checked.
STANDARD_REACTIONS = frozenset(
    "+1 thumbsup heart sparkling_heart sob joy skull fire eyes tada star pray wave "
    "rocket raised_hands clap 100 salute saluting_face thinking_face broken_heart birthday".split()
)
# Turns where a reaction lands on the message being answered. Shortcut, emoji
# and scheduled turns are jobs, so they always answer in words.
UNPROMPTED_TRIGGERS = frozenset({"ambient", "thread_followup"})
REACTION_TRIGGERS = UNPROMPTED_TRIGGERS | {"mention", "dm", "mpim_mention", "named"}
_REACT_RE = re.compile(r"`*\[REACT\b([^\]\n]*)\]`*", re.IGNORECASE)
_EMOJI_NAME_RE = re.compile(r"`:([a-z0-9_+'-]+):`")


def reaction_names(palette: str) -> frozenset[str]:
    """Every emoji the bot may react with: the checked pack plus standard ones."""
    return STANDARD_REACTIONS | frozenset(_EMOJI_NAME_RE.findall(palette or ""))


def split_reaction(answer: str, allowed: frozenset[str]) -> tuple[str, str]:
    """Take the ``[REACT:name]`` marker off an answer: ``(text, emoji name)``.

    The marker never reaches Slack, even when the name is not one we know. Only
    the first allowed name counts.
    """
    text = answer or ""
    found = [
        name.lower()
        for body in _REACT_RE.findall(text)
        for name in re.findall(r"[A-Za-z0-9_+'-]+", body)
    ]
    if not _REACT_RE.search(text):
        return text, ""
    text = re.sub(r"[ \t]+\n", "\n", _REACT_RE.sub("", text)).strip()
    return text, next((name for name in found if name in allowed), "")


_PSEUDO_TOOL_RE = re.compile(
    r"(?:^|[\s(\[])"
    r"(?:calls?|calling|invokes?|invoking|runs?|running|uses?|using|reruns?|rerunning)"
    r"\s+[`'\"]?(?P<name>[a-z][a-z0-9_]{2,})",
    re.IGNORECASE,
)

# A tool call blocks until it returns. Anything "still loading" or queued for a
# rerun is the model stalling, not a real state.
_STALLED_STATUS_RE = re.compile(
    r"\bi(?:'ll| will)\s+(?:rerun|re-run|try again|check again)\b"
    r"|\bi\s+(?:don'?t|do not)\s+have\s+(?:a|the)\s+result\b"
    r"|\b(?:still|yet)\s+(?:waiting|loading|running|searching)\b"
    r"|\bsearch(?:ing)?\s+(?:is|still)\s+(?:running|loading|pending)\b",
    re.IGNORECASE,
)

# Prompt values can come from channel names, stored notes or model-written
# content. Substitute in one pass so a literal `{memory}` inside one of those
# values is not expanded into another prompt section.
_PROMPT_PLACEHOLDER_RE = re.compile(r"\{[a-z][a-z0-9_]*\}")


def looks_like_pseudo_tool_call(text: str, tool_names: frozenset[str] | set[str]) -> bool:
    """True when the model described or stalled on a tool instead of using it."""
    if not text:
        return False
    if _STALLED_STATUS_RE.search(text):
        return True
    if not tool_names:
        return False
    names = {name.lower() for name in tool_names}
    return any(
        match.group("name").lower() in names
        for match in _PSEUDO_TOOL_RE.finditer(text)
    )


def render_prompt(template: str, values: dict[str, str]) -> str:
    """Fill ``{placeholders}`` from ``values`` in one pass.

    A value can be a channel name, a stored note or model-written text. Because
    substitution happens once, a literal ``{memory}`` inside one of those values
    stays literal instead of pulling in another prompt section.
    """
    return _PROMPT_PLACEHOLDER_RE.sub(
        lambda match: values.get(match.group(0), match.group(0)), template
    )


def tool_call_signature(name: str, arguments: str | None) -> str:
    """Stable identity for a tool call, so an identical repeat is detectable."""
    try:
        parsed = json.loads(arguments or "{}")
        args = json.dumps(parsed, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        args = (arguments or "").strip()
    return f"{name}:{args}"


def _empty_from_length(response: Any) -> bool:
    """True when the token cap cut the reply off before any text or tool call."""
    try:
        choice = response.choices[0]
    except (AttributeError, IndexError, TypeError):
        return False
    message = getattr(choice, "message", None)
    if (getattr(message, "content", None) or "").strip():
        return False
    if getattr(message, "tool_calls", None):
        return False
    return str(getattr(choice, "finish_reason", "") or "") == "length"


# Backstop for the prompt's own self-veto: catches the bot describing *its own*
# setup in a public channel. General tech words (anthropic, oauth, ssh, api key,
# .env, token...) are normal coding-help vocabulary and only count when the bot
# says they're its own; matching them bare vetoed every "how do i get claude in
# opencode" answer.
#
# The bot is open source, so which model it runs and how it is wired (tools,
# sandbox, prompt, providers) may be said in public. What stays out is the
# owner's private side: secrets, where it is hosted, its data and logs, and
# the owner's linked accounts.
_SELF = r"(?:my|our|the bot'?s|nugget'?s|the owner'?s)"
_INTERNAL_THING = (
    r"(?:own\s+)?(?:host|server|vps|box|tokens?|api\s+keys?|keys?|"
    r"credentials?|database|db|sqlite|\.env|env\s+file|logs?|"
    r"github\s+token|bot\s+token|user\s+token)"
)
_OWNER_DATA = (
    r"(?:calendar|inbox|e?mails?|gmail|dms?|notes|tasks|drive|"
    r"private\s+channels?|accounts?)"
)
PRIVATE_DETAIL_RE = re.compile(
    r"(?:/|\b)nugget\s+setup\b"
    r"|\brepo_url\b"
    rf"|\b{_SELF}\s+{_INTERNAL_THING}(?![\w])"
    # Saying the bot handles the owner's calendar is fine; quoting from it is
    # not. Only a lookup phrasing ("in the owner's inbox", "the owner's
    # calendar says") counts.
    rf"|\b(?:in|from|on)\s+the\s+owner'?s\s+{_OWNER_DATA}(?![\w])"
    rf"|\bthe\s+owner'?s\s+{_OWNER_DATA}\s+"
    r"(?:says|said|shows|showed|has|had|lists|listed|mentions|mentioned)\b"
    r"|\bi(?:'m|\s+am)\s+(?:hosted|deployed)\s+(?:on|at|in)\b"
    r"|\b(?:the\s+)?(?:host|server|vps|box)\s+i\s+run\s+on\b",
    re.IGNORECASE,
)


VOLATILE_KEYS = ("{now}", "{jev}")
TURN_NOTE_POINTER = "see the turn note right after these instructions"
TURN_NOTE = (
    "turn note (values that change every message):\n"
    "- current time: {now}\n"
    "- jev's read on the message: {jev}\n"
    # Last thing the model reads: the ops manual above it is thousands of words
    # of procedure, and without this its tone leaks into ordinary chat.
    "- voice: typed fast in a group chat, not written. a few words on one line, lowercase, no "
    "period at the end. one thought with no comma in it, no second line, no question tacked on, "
    "no crafted one-liners. real help gets the room it needs, one step at a time. plain and kind "
    "when someone is hurting or something is broken. `[REACT:name]` reacts to their message, with "
    "your words or instead of them."
)


def _log_prompt_cache(model: str, usage: Any, prompt_tokens: int) -> None:
    """Log cache reads/writes so it's visible whether the gateway honours them.

    OpenRouter-style gateways report ``prompt_tokens_details.cached_tokens``
    (read) and ``cache_write_tokens`` (written). Absent fields mean the
    gateway either dropped the breakpoints or doesn't report them.
    """
    if not wants_prompt_cache(model):
        return
    details = getattr(usage, "prompt_tokens_details", None)
    if isinstance(details, dict):
        read, written = details.get("cached_tokens"), details.get("cache_write_tokens")
    else:
        read = getattr(details, "cached_tokens", None)
        written = getattr(details, "cache_write_tokens", None)
    logger.info(
        "prompt cache %s: read=%s written=%s of %s input tokens",
        model,
        read if read is not None else "n/a",
        written if written is not None else "n/a",
        prompt_tokens,
    )


_IMAGE_ERROR_PHRASES = (
    "valid image",
    "image data",
    "image format",
    "image processing",
    "supported image",
    "measure image",
)


def _error_status(exc: Exception) -> int | None:
    """The HTTP status a provider error carries, if it carries one.

    OpenAI-style exceptions expose ``status_code``; other clients only leave
    ``Error code: 400`` in the message. A wrapped upstream error can mention a
    nested 401 of its own, which must not be mistaken for ours.
    """
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    match = re.match(r"Error code:\s*(\d{3})", str(exc) or "")
    return int(match.group(1)) if match else None


def _context_limit_error(exc: Exception) -> bool:
    """True when the provider rejected the prompt for being too long."""
    if _error_status(exc) == 413:
        return True
    lower = str(exc or "").lower()
    return any(marker in lower for marker in _CONTEXT_LIMIT_MARKERS)


def _context_window_limit(text: str) -> int | None:
    """The model's context-window token limit, when the provider states it."""
    for pattern in _CONTEXT_WINDOW_PATTERNS:
        match = re.search(pattern, text or "", re.IGNORECASE)
        if not match:
            continue
        try:
            value = int(match.group(1))
        except (TypeError, ValueError):
            continue
        if value >= 1000:
            return value
    return None


def _image_input_error(lower: str) -> bool:
    """True when the provider rejected the image payload itself."""
    if "image" not in lower:
        return False
    return any(phrase in lower for phrase in _IMAGE_ERROR_PHRASES)


def _auth_rejected(status: int | None, lower: str) -> bool:
    """True when the provider rejected our credentials, not a nested upstream key."""
    if status == 401:
        return True
    if status is not None:
        return False
    return (
        "api key" in lower
        or "unauthorized" in lower
        or "invalid_auth" in lower
    )


class QuotaExhausted(RuntimeError):
    """Hack Club AI is unavailable and the fallback could not answer either."""

    def __init__(
        self,
        primary: str,
        fallback: str | None = None,
        *,
        kind: str = KIND_UNKNOWN,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.kind = kind or KIND_UNKNOWN
        detail = f"primary: {primary}"
        if fallback:
            detail += f"; fallback: {fallback}"
        super().__init__(detail)
CODE_TOOLS = {
    "sandbox",
    "github_write",
    "api_request",
    "browser",
    "run_code",
    "inspect_code",
    "clone_repo",
}
CODE_HINT_RE = re.compile(
    r"\b(?:pr|pull\s+request|merge|commit|branch|repo(?:sitory)?|sandbox|"
    r"patch|diff|review|deploy|build|test(?:s|ing)?|debug|fix|refactor|"
    r"typescript|python|javascript|docker|github)\b",
    re.IGNORECASE,
)
# CODE_HINT_RE is right for "keep tools on", but too eager for picking the code
# model: "i failed the test" and "review this movie" are not code. One of these
# is enough on its own; the everyday words need a second code-ish signal.
STRONG_CODE_RE = re.compile(
    r"\b(?:prs?|pull\s+requests?|commits?|repo(?:s|sitory|sitories)?|sandbox|"
    r"refactor|debug(?:ging)?|traceback|stack\s*trace|typescript|python|"
    r"javascript|docker(?:file)?|github|codebase|unit\s+tests?|pytest)\b"
    r"|```|(?<![\w.-])[\w.-]+/[\w.-]+#\d+\b"
    r"|(?<![\w/-])(?!(?:node|next|nuxt|vue|react|three|express)\.js\b)[\w/-]+\.(?:py|js|jsx|ts|tsx|rs|go|java|c|cpp|h|css|html|sh|sql|ya?ml|toml|json)\b",
    re.IGNORECASE,
)
WEAK_CODE_RE = re.compile(
    r"\b(merge|branch|patch|diff|review|deploy|build|tests?|testing|fix|code|"
    r"function|endpoint|bug|error|script|compile|lint|ci)\b",
    re.IGNORECASE,
)
SIMPLE_CHAT_RE = re.compile(
    r"\b(?:search|look\s+up|check|find|open|run|build|deploy|fix|review|"
    r"summar(?:y|ize|ise)|tldr|recap|catch\s*up|remind|schedule|email|"
    r"calendar|github|pr|repo|sandbox|file|image|chart|deck|hackatime|"
    r"weather|docs?|link|upload|download|browser|api|emoji|export)\b",
    re.IGNORECASE,
)
# Small talk can skip tools. Anything that points at workspace data ("is 42253
# in #confessions yet") must not, or the fast model has no way to look it up and
# starts narrating a tool call instead.
SMALL_TALK_RE = re.compile(
    r"^(?:hi|hey|hello|yo|sup|gm|gn|good\s+(?:morning|night)|what'?s\s+up|"
    r"wassup|how\s+are\s+you|how'?s\s+it\s+going|who\s+are\s+you|"
    r"what\s+are\s+you|thanks|thank\s+you|ty|lol|lmao|nice|cool|ok|okay|"
    r"sure|yes|no|nah|yeah|yep|nope|same|fair|true|real|bet|word)\b",
    re.IGNORECASE,
)
DATA_HINT_RE = re.compile(
    r"#\w|\b(?:thread|channel|slack|confession|message|posted|search|find|"
    r"look\s*up|anyone|someone|did|does|has|have|yet|still|latest|recent|"
    r"number|id|tldr|recap|summary)\b|\d{3,}",
    re.IGNORECASE,
)


def wants_code_model(text: str) -> bool:
    """Whether this message should start on the code model.

    A miss is cheap: the turn moves to the code model by itself after its first
    code tool call. A false hit puts small talk on the slower, pricier model.
    """
    clean = text or ""
    if STRONG_CODE_RE.search(clean):
        return True
    return len({m.group(1).lower() for m in WEAK_CODE_RE.finditer(clean)}) >= 2


def include_ops_manual(
    *, is_owner: bool, is_admin: bool, secret: bool, is_dm: bool, trigger: str
) -> bool:
    """Operator DMs and explicit tool requests get the manual, not public chat."""
    if secret or not (is_owner or is_admin):
        return False
    return is_dm or trigger in {"reaction", "shortcut"}


def sync_prompt_digest(db: Database, template: str) -> int:
    """Clear old chat turns when the persona changes.

    The model learns style from the assistant messages in its history, so after
    a prompt rewrite the old voice keeps leaking through. Resetting on a new
    prompt hash starts every conversation on the new voice. Notes are untouched.
    """
    digest = hashlib.sha256(template.encode("utf-8")).hexdigest()
    previous = db.kv_get(PROMPT_DIGEST_KEY)
    if previous == digest:
        return 0
    cleared = db.clear_all_history()
    db.kv_set(PROMPT_DIGEST_KEY, digest)
    logger.info(
        "persona changed (%s -> %s); cleared %s stored turns",
        (previous or "none")[:8],
        digest[:8],
        cleared,
    )
    return cleared

# How this turn started, in words the persona can act on. The model can't tell
# a mention from an ambient chiming-in otherwise, because mentions are stripped
# before they reach it.
TRIGGER_TEXT = {
    "dm": "this is a direct message to you.",
    "mention": "you were @mentioned in the latest message.",
    "mpim_mention": "you were @mentioned in a group DM.",
    "named": "someone addressed you by name in a channel message without an @mention.",
    "reaction": "someone reacted to a message to ask you to act on it.",
    "shortcut": "someone used a message shortcut on this message.",
    "thread_followup": "someone replied in a thread you are already part of.",
    "ambient": "nobody addressed you. you chose to chime in on the latest message because you thought you could help.",
    "scheduled": "this prompt fired from a scheduled task; the user is not watching live. do the work and post the result in this thread.",
}


class Agent:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        client,
        user_client=None,
        bot_user_id: str,
        user_id: str = "",
        budget: Budget | None = None,
        team_id: str = "",
    ) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self.user_client = user_client
        self.bot_user_id = bot_user_id
        self.user_id = user_id
        self.budget = budget or Budget(settings, db)
        configured_provider = getattr(settings, "ai_provider", "auto")
        self.llm = make_chat_client(
            provider=configured_provider,
            base_url=settings.ai_base_url,
            api_key=settings.ai_api_key,
            timeout=60.0,
            max_retries=1,
        )
        self._primary_sig: tuple[str, str, str | None] = (
            detect_provider(configured_provider, settings.ai_base_url),
            settings.ai_base_url,
            settings.ai_api_key,
        )
        self._fallback_client: ChatClient | None = None
        self._fallback_sig: tuple[str, str, str] | None = None
        self.toolbox = Toolbox(settings, db)
        self.memory = MemoryIndex(
            settings, self._embedding_client(), auto_client=False
        )
        self._embedding_tasks: set[asyncio.Task] = set()
        self.system_template = PROMPT_PATH.read_text(encoding="utf-8")
        self.ops_template = OPS_PATH.read_text(encoding="utf-8")
        self.workspace_emoji = workspace_emoji_palette(team_id)
        self.reactions = reaction_names(self.workspace_emoji)
        sync_prompt_digest(
            self.db,
            f"{self.system_template}\n\n{self.ops_template}\n\n{self.workspace_emoji}",
        )

    def _primary_kind(self) -> str:
        """Protocol for AI_BASE_URL, honoring a runtime override."""
        return main_provider(self.settings, self.db)

    def _primary(self) -> ChatClient:
        """Return the main client, rebuilding it if the protocol changed."""
        signature = (
            self._primary_kind(),
            self.settings.ai_base_url,
            self.settings.ai_api_key,
        )
        if signature != self._primary_sig:
            self.llm = make_chat_client(
                provider=signature[0],
                base_url=signature[1],
                api_key=signature[2],
                timeout=60.0,
                max_retries=1,
            )
            self._primary_sig = signature
        return self.llm

    def _primary_label(self) -> str:
        return (
            "hack club ai"
            if is_hackclub_ai(self.settings.ai_base_url)
            else "the main ai"
        )

    def _tracks_hackclub_quota(self) -> bool:
        return is_hackclub_ai(self.settings.ai_base_url)

    def _embedding_client(self) -> Any | None:
        """Semantic memory needs an OpenAI-compatible embedding endpoint."""
        raw_base = getattr(self.settings, "ai_embedding_base_url", "")
        base_url = raw_base.strip() if isinstance(raw_base, str) else ""
        if base_url:
            raw_key = getattr(self.settings, "ai_embedding_api_key", None)
            api_key = raw_key.strip() if isinstance(raw_key, str) else ""
            return AsyncOpenAI(
                api_key=api_key or self.settings.ai_api_key or "missing",
                base_url=base_url.rstrip("/"),
                timeout=30.0,
                max_retries=1,
            )
        if self._primary_kind() == PROVIDER_OPENAI:
            return self.llm
        return None

    def _remember(
        self,
        *,
        message_id: int,
        conversation: str,
        role: str,
        user_id: str | None,
        text: str,
    ) -> None:
        if not self.memory.enabled or not message_id:
            return
        task = asyncio.create_task(
            self.memory.remember(
                self.db,
                message_id=message_id,
                conversation=conversation,
                role=role,
                user_id=user_id,
                text=text,
            )
        )
        self._embedding_tasks.add(task)
        task.add_done_callback(self._embedding_tasks.discard)

    async def reply(
        self,
        *,
        conversation: str,
        user_id: str,
        text: str,
        channel_id: str | None,
        thread_ts: str | None,
        is_dm: bool,
        is_mpim: bool = False,
        trigger: str = "mention",
        jev: str = "",
        images: list[str] | None = None,
        context: str = "",
        public_veto: bool = False,
        safety_review: bool = False,
        client: AsyncWebClient | None = None,
        secret: Any | None = None,
        message_ts: str | None = None,
        progress: Any | None = None,
        meta: dict[str, Any] | None = None,
    ) -> str:
        """Run one agent turn (with tools) and persist both sides of it."""
        if not self.settings.ai_enabled:
            return "my ai brain isn't configured yet. add AI_API_KEY and restart me."
        started_at = time.perf_counter()
        spent_before = (
            self.db.ai_spend(utc_day(), user_id) if self.db is not None else 0.0
        )
        used_tools: list[str] = []
        trigger_text = text
        if context.strip():
            text = (
                "[recent channel context, for reference]\n"
                f"{context.strip()}\n"
                "[end context]\n\n"
                f"[latest message]\n{text}"
            )

        active_client = client or self.client
        is_user_identity = bool(self.user_client and active_client == self.user_client)
        boi_name = assistant_name(self.settings, self.db)
        active_identity = (
            f"{boi_name} (personal assistant user account)"
            if is_user_identity
            else f"{self.settings.bot_name} (workspace bot app)"
        )
        active_identity_name = boi_name if is_user_identity else self.settings.bot_name
        assistant_id = (self.user_id or getattr(runtime, "user_id", "")) or "unknown"
        active_identity_id = (
            assistant_id if is_user_identity else (self.bot_user_id or "unknown")
        )
        owner_client = getattr(runtime, "owner_client", None)
        owner_posting = bool(owner_client)
        assistant_identity = bool(self.user_client)
        bot_model, bot_fallback, assistant_model, assistant_fallback = self._model_settings()
        code_model, code_fallback = self._code_model_settings()
        tts_model = tts.voice_config(self.settings, self.db).model or "none"
        imagine_model = (
            image_settings.imagine_config(self.settings, self.db).model or "none"
        )
        fast_model = self._fast_model() or "none"
        history = (
            secret.history(self.settings.ai_history_limit)
            if secret is not None
            else self.db.history(conversation, self.settings.ai_history_limit)
        )
        role = "owner" if user_id == self.settings.owner_user_id else "guest"
        location = await self._location(
            channel_id, is_dm, is_mpim=is_mpim, client=active_client
        )
        memory = (
            "none"
            if secret is not None
            else (
                get_user_memory_prompt(self.db, self.settings, user_id)
                if (role == "owner" or self.settings.is_admin(user_id))
                else "none"
            )
        )
        integrations_text = integrations.prompt_integration_lines(
            self.db,
            self.settings,
            private=bool(is_dm and self._private_speaker(user_id)),
            owner_posting=owner_posting,
            assistant_identity=assistant_identity,
            bot_model=bot_model,
            assistant_model=assistant_model,
        )
        quota_text = (
            prompt_status(
                self.db,
                fallback=fallback_provider(self.settings, self.db) is not None,
            )
            if self._tracks_hackclub_quota()
            else "this instance does not use hack club ai, so the hacai quota does not apply."
        )
        values = {
            "{bot_name}": self.settings.bot_name,
            "{assistant_name}": boi_name,
            "{bot_user_id}": self.bot_user_id or "unknown",
            "{assistant_user_id}": assistant_id,
            "{active_identity_name}": active_identity_name,
            "{active_identity_user_id}": active_identity_id,
            "{active_identity}": active_identity,
            "{now}": format_now(self.settings),
            "{user_id}": user_id,
            "{is_owner}": "yes" if role == "owner" else "no",
            "{is_admin}": "yes" if self.settings.is_admin(user_id) else "no",
            "{is_moderator}": "yes" if self.settings.is_moderator(user_id) else "no",
            "{owner_id}": self.settings.owner_user_id,
            "{location}": location,
            "{trigger}": TRIGGER_TEXT.get(trigger, TRIGGER_TEXT["mention"]),
            "{jev}": jev or "no extra classification",
            "{memory}": memory,
            "{integrations}": integrations_text,
            "{quota}": quota_text,
            "{ai_model}": bot_model,
            "{ai_fallback_model}": bot_fallback or "none",
            "{ai_assistant_model}": assistant_model,
            "{ai_assistant_fast_model}": fast_model,
            "{ai_assistant_fallback_model}": assistant_fallback or "none",
            "{ai_code_model}": code_model
            or "not set (tool-heavy turns use the chat model)",
            "{ai_code_fallback_model}": code_fallback or "none",
            "{imagine_model}": imagine_model,
            "{tts_model}": tts_model,
            "{gate_model}": self.settings.ai_gate_model or "none",
            "{repo_url}": self.settings.repo_url,
            "{workspace_emoji}": self.workspace_emoji,
        }

        # Values that change every turn go in a short note after the big
        # prompt instead of inside it, so the prompt itself is byte-identical
        # between turns and a provider can serve it from its prompt cache.
        stable_values = {**values, **{key: TURN_NOTE_POINTER for key in VOLATILE_KEYS}}
        turn_note = render_prompt(TURN_NOTE, values)

        def render(template: str) -> str:
            return render_prompt(template, stable_values)

        core_system = render(self.system_template)
        include_ops = include_ops_manual(
            is_owner=role == "owner",
            is_admin=self.settings.is_admin(user_id),
            secret=secret is not None,
            is_dm=is_dm,
            trigger=trigger,
        )
        template = self.system_template
        if include_ops:
            template = f"{template.rstrip()}\n\n{self.ops_template}"
        system = render(template)
        logger.debug("prompt mode: %s", "core+ops" if include_ops else "core")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "system", "content": turn_note},
        ]
        if secret is not None:
            from bot.features.dm_chats import SECRET_SYSTEM

            messages.append({"role": "system", "content": SECRET_SYSTEM})
        messages.extend(fit_history(history, text, self.settings.ai_max_context_chars))
        if images:
            user_content: list[dict[str, Any]] = [
                {"type": "text", "text": text[: self.settings.ai_max_context_chars] or "Look at this image."}
            ]
            for img in images:
                user_content.append({"type": "image_url", "image_url": {"url": img}})
            messages.append({"role": "user", "content": user_content})
            stored_text = text if not images else f"{text} [image attached]".strip()
            if secret is not None:
                secret.add("user", user_id, stored_text)
            else:
                message_id = self.db.add_message(conversation, "user", user_id, stored_text)
                self._remember(
                    message_id=message_id,
                    conversation=conversation,
                    role="user",
                    user_id=user_id,
                    text=stored_text,
                )
        else:
            messages.append({"role": "user", "content": text[: self.settings.ai_max_context_chars]})
            if secret is not None:
                secret.add("user", user_id, text)
            else:
                message_id = self.db.add_message(conversation, "user", user_id, text)
                self._remember(
                    message_id=message_id,
                    conversation=conversation,
                    role="user",
                    user_id=user_id,
                    text=text,
                )

        ctx = ToolContext(
            db=self.db,
            settings=self.settings,
            client=active_client,
            user_client=self.user_client,
            bot_user_id=self.bot_user_id,
            user_id=user_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
            is_dm=is_dm,
            is_owner=user_id == self.settings.owner_user_id,
            is_admin=self.settings.is_admin(user_id),
            is_user_identity=is_user_identity,
            bot_client=self.client,
            owner_client=owner_client,
            assistant_user_id=active_identity_id,
            ephemeral=secret is not None,
            trigger_text=trigger_text[:6000],
            context_text=context[:6000],
            message_ts=message_ts,
            conversation=conversation,
        )

        answer = ""
        # Judge the message itself: `text` may carry other people's lines as
        # context, and a repo link in those is not a code request.
        code_mode = wants_code_model(trigger_text)
        fast_chat = bool(
            is_user_identity
            and not code_mode
            and self._simple_chat(text, images=images)
        )
        extra_tools: frozenset[str] = frozenset()
        try:
            if self.settings.thread_summary_allowed(channel_id) is True:
                extra_tools = frozenset({"summarize_thread"})
        except Exception:  # noqa: BLE001 - a broken policy must fail closed
            extra_tools = frozenset()
        tool_names = self._visible_tool_names(
            is_owner=ctx.is_owner or ctx.is_admin,
            ephemeral=secret is not None,
            extra_tools=extra_tools,
        )
        used_fallback = False
        failed = False
        fallback_kind = ""
        seen_calls: dict[str, int] = {}
        rounds = 0
        stalled = False
        nudged = False
        max_rounds = (
            MAX_OWNER_TOOL_ROUNDS if (ctx.is_owner or ctx.is_admin) else MAX_TOOL_ROUNDS
        )
        try:
            while rounds < max_rounds:
                rounds += 1
                response, provider = await self._chat(
                    messages,
                    tools=not fast_chat,
                    user_id=user_id,
                    is_user_identity=is_user_identity,
                    code=code_mode,
                    fast=fast_chat,
                    is_owner=ctx.is_owner or ctx.is_admin,
                    ephemeral=secret is not None,
                    extra_tools=extra_tools,
                    loaded_tools=frozenset(ctx.loaded_tools),
                    fallback_system=core_system,
                )
                if provider == "fallback" and not fallback_kind:
                    fallback_kind = self._current_fallback_kind()
                used_fallback = used_fallback or provider == "fallback"
                message = response.choices[0].message
                tool_calls = message.tool_calls or []
                content = (message.content or "").strip()

                if not tool_calls:
                    if looks_like_pseudo_tool_call(content, tool_names):
                        if nudged:
                            # It keeps narrating instead of acting. Drop the bad
                            # text and force a real answer below.
                            logger.info("model kept writing pseudo tool calls")
                            stalled = True
                            break
                        nudged = True
                        # It wanted a tool. The fast path has tools off, which is
                        # what makes models narrate calls in the first place.
                        fast_chat = False
                        messages.append({"role": "assistant", "content": content})
                        messages.append({"role": "user", "content": PSEUDO_TOOL_NUDGE})
                        continue
                    answer = content
                    break

                fast_chat = False
                signatures = [
                    tool_call_signature(call.function.name, call.function.arguments)
                    for call in tool_calls
                ]
                if any(
                    seen_calls.get(sig, 0) >= MAX_IDENTICAL_TOOL_CALLS
                    for sig in signatures
                ):
                    logger.info("tool loop: identical call repeated, forcing an answer")
                    stalled = True
                    break
                for sig in signatures:
                    seen_calls[sig] = seen_calls.get(sig, 0) + 1

                payload: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.content or "",
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.function.name,
                                "arguments": call.function.arguments or "{}",
                            },
                        }
                        for call in tool_calls
                    ],
                }
                messages.append(payload)
                for call in tool_calls:
                    used_tools.append(call.function.name)
                    await self._progress_step(progress, call.function.name)
                    try:
                        args = json.loads(call.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    started = time.monotonic()
                    result = await self.toolbox.execute(call.function.name, args, ctx)
                    # One line per call so a slow or wrong turn can be traced
                    # from the log; argument values stay out (they can be private).
                    tool_failed = result.lstrip().startswith('{"error"')
                    logger.info(
                        "tool %s round=%d %.1fs %d chars%s",
                        call.function.name,
                        rounds,
                        time.monotonic() - started,
                        len(result),
                        f" error={result[:160]!r}" if tool_failed else "",
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": result[:MAX_TOOL_RESULT],
                        }
                    )
                if any(call.function.name in CODE_TOOLS for call in tool_calls):
                    code_mode = True

            if stalled or not answer:
                await self._progress_step(progress, "final_answer")
                answer = await self._final_answer(
                    messages,
                    user_id=user_id,
                    is_user_identity=is_user_identity,
                    code=code_mode,
                    fast=fast_chat,
                    is_owner=ctx.is_owner or ctx.is_admin,
                    ephemeral=secret is not None,
                    extra_tools=extra_tools,
                    loaded_tools=frozenset(ctx.loaded_tools),
                    fallback_system=core_system,
                )
            if answer and looks_like_pseudo_tool_call(answer, tool_names):
                logger.info("dropped an answer that narrated a tool call")
                answer = ""
            if not answer and trigger not in {"ambient", "thread_followup"}:
                answer = "couldn't get a clean answer out of that. mind rephrasing?"
        except BudgetExceeded as exc:
            logger.warning("ai budget exhausted: %s", exc)
            answer = _budget_text(exc)
            failed = True
        except Exception as exc:
            logger.exception("agent completion failed")
            # Provider text, env names and setup commands are for the people who
            # can act on them, in private. Everyone else gets what happened and
            # what to do next.
            answer = self._friendly_error(
                exc,
                model=self._models_for(is_user_identity, code=code_mode)[0],
                detailed=is_dm and (ctx.is_owner or ctx.is_admin),
            )
            failed = True
            fallback_detail = getattr(exc, "fallback", None)
            if (
                isinstance(exc, QuotaExhausted)
                and fallback_detail
                and is_dm
                and (ctx.is_owner or ctx.is_admin)
            ):
                # The owner is the one who can fix the fallback; tell them why,
                # but only in a DM: provider errors can name internal endpoints.
                answer += f"\nfallback said: `{redact_error(fallback_detail)}`"

        # Public backstop, first pass: an answer that describes the bot's own
        # setup gets one rewrite without it, so the question still gets answered
        # here instead of a bare "dm me".
        answer, reaction = split_reaction(answer, self.reactions)
        answer = normalize_no_reply(answer)
        if failed or trigger not in REACTION_TRIGGERS:
            reaction = ""
        if answer == NO_REPLY:
            reaction = ""  # staying out means staying out, even when asked
        vetoed_original = ""
        first_hit = (
            PRIVATE_DETAIL_RE.search(answer)
            if public_veto and answer and not failed
            else None
        )
        if first_hit:
            vetoed_original = answer
            logger.info("public veto: rewriting answer (matched %r)", first_hit.group(0))
            answer = await self._public_rewrite(
                messages,
                answer,
                first_hit.group(0),
                user_id=user_id,
                is_user_identity=is_user_identity,
                is_owner=ctx.is_owner or ctx.is_admin,
                fallback_system=core_system,
            )
            answer, _ = split_reaction(answer, self.reactions)
            answer = normalize_no_reply(answer)
            reaction = ""

        if meta is not None:
            spent_after = (
                self.db.ai_spend(utc_day(), user_id) if self.db is not None else 0.0
            )
            meta.update(
                {
                    "model": self._models_for(
                        is_user_identity, code=code_mode, fast=fast_chat
                    )[0],
                    "tools": used_tools,
                    "rounds": rounds,
                    "latency_ms": int((time.perf_counter() - started_at) * 1000),
                    "cost_usd": max(0.0, spent_after - spent_before),
                    "fallback": used_fallback,
                    "identity": "boi" if is_user_identity else "bot",
                    "author_id": active_identity_id,
                }
            )

        answer = format_mrkdwn(answer)
        if failed:
            # Our own fixed text: nothing to screen, nothing to rewrite with a
            # provider that is down, and nothing worth learning from later. An
            # unprompted turn that broke stays quiet.
            return "" if trigger in {"ambient", "thread_followup"} else answer
        if reaction and not answer.strip():
            # The reaction is the whole reply. Callers see "" and post nothing;
            # meta["reaction"] is how they tell it apart from silence.
            if secret is None and await self._add_reaction(
                active_client, channel_id, message_ts, reaction
            ):
                # Kept in history so the next turn knows this one was answered.
                self.db.add_message(
                    conversation, "assistant", self.bot_user_id, f"[REACT:{reaction}]"
                )
                if meta is not None:
                    meta["reaction"] = reaction
                return ""
            if trigger in UNPROMPTED_TRIGGERS:
                return ""
            # Couldn't react, but they were talking to us: send the emoji instead.
            answer, reaction = f":{reaction}:", ""
        if safety_review and answer and answer.strip() not in {"[NO_REPLY]", "NO_REPLY"}:
            gate = getattr(runtime, "gate", None)
            if gate is None:
                gate = Gate(self.settings, budget=self.budget)
            verdict = await gate.review(answer, user_id=user_id)
            if not verdict.allowed:
                if verdict.unavailable:
                    logger.info("conduct veto: safety check down, held a public reply")
                    # Someone asked; tell them why instead of going silent.
                    # Unprompted turns just stay quiet.
                    if trigger in {"ambient", "thread_followup"}:
                        return ""
                    return SAFETY_CHECK_DOWN
                logger.info("conduct veto: suppressed an unsafe public reply")
                return ""
        veto_hit = PRIVATE_DETAIL_RE.search(answer) if public_veto and answer else None
        rewrite_failed = bool(vetoed_original) and (
            not answer.strip() or answer.strip() in {"[NO_REPLY]", "NO_REPLY"}
        )
        if veto_hit or rewrite_failed:
            logger.info(
                "public veto: suppressed answer with internal details (matched %r)",
                veto_hit.group(0) if veto_hit else "rewrite came back empty",
            )
            # Going silent after a real question looks like a crash. Unprompted
            # turns still stay quiet, but an asked-for reply gets a safe line.
            if trigger in {"ambient", "thread_followup"}:
                return ""
            # The owner and admins may see the bot's setup, so hand them the
            # full answer in a DM instead of telling them to go ask there.
            if (ctx.is_owner or ctx.is_admin) and await self._dm_vetoed_answer(
                user_id, channel_id, format_mrkdwn(vetoed_original or answer)
            ):
                return PUBLIC_VETO_DM_REPLY
            return PUBLIC_VETO_REPLY
        if used_fallback and answer.strip() not in {"", "[NO_REPLY]", "NO_REPLY"}:
            answer = f"{answer}\n\n{self._fallback_footer(fallback_kind)}"

        if answer and answer.strip() not in {"[NO_REPLY]", "NO_REPLY"}:
            if secret is not None:
                secret.add("assistant", None, answer)
            else:
                message_id = self.db.add_message(
                    conversation, "assistant", self.bot_user_id, answer
                )
                self._remember(
                    message_id=message_id,
                    conversation=conversation,
                    role="assistant",
                    user_id=None,
                    text=answer,
                )
                if (
                    reaction
                    and await self._add_reaction(
                        active_client, channel_id, message_ts, reaction
                    )
                    and meta is not None
                ):
                    meta["reaction"] = reaction
            return answer
        if not answer and trigger in {
            "mention",
            "dm",
            "mpim_mention",
            "named",
            "reaction",
            "shortcut",
        }:
            return "hmm, i blanked. try again?"
        return ""

    @staticmethod
    async def _add_reaction(
        client: Any, channel_id: str | None, message_ts: str | None, name: str
    ) -> bool:
        """React to the message being answered. True when the reaction is there."""
        if client is None or not channel_id or not message_ts:
            return False
        try:
            await client.reactions_add(channel=channel_id, timestamp=message_ts, name=name)
        except Exception as exc:  # noqa: BLE001 - a reaction is never worth failing a turn
            code = error_code(exc)
            if code != "already_reacted":
                logger.info("could not react with %s: %s", name, code)
                return False
        return True

    async def _progress_step(self, progress: Any | None, tool_name: str) -> None:
        """Best-effort status update; never let presentation break a turn."""
        if progress is None:
            return
        try:
            from bot.features.progress import progress_label

            await progress.step(
                progress_label(tool_name),
                final=tool_name == "final_answer",
            )
        except Exception:  # noqa: BLE001 - progress is not part of the answer
            logger.debug("progress update failed", exc_info=True)

    def _visible_tool_names(
        self,
        *,
        is_owner: bool,
        ephemeral: bool,
        extra_tools: frozenset[str],
    ) -> frozenset[str]:
        """Every real tool name, for spotting narrated calls.

        This intentionally includes deferred tools: the model should still be
        nudged when it writes "calls github_write" instead of loading it.
        """
        try:
            return self.toolbox.all_tool_names()
        except Exception:  # detection is best-effort
            logger.debug("could not list tool names", exc_info=True)
            return frozenset()

    async def _final_answer(
        self,
        messages: list[dict[str, Any]],
        *,
        user_id: str,
        is_user_identity: bool,
        code: bool,
        fast: bool,
        is_owner: bool,
        ephemeral: bool,
        extra_tools: frozenset[str],
        loaded_tools: frozenset[str] = frozenset(),
        fallback_system: str | None = None,
    ) -> str:
        """Ask for a plain answer with tools off, so a loop can't swallow the turn."""
        final_messages = list(messages)
        final_messages.append({"role": "system", "content": FORCE_ANSWER_NUDGE})
        try:
            response, _ = await self._chat(
                final_messages,
                tools=False,
                user_id=user_id,
                is_user_identity=is_user_identity,
                code=code,
                fast=fast,
                is_owner=is_owner,
                ephemeral=ephemeral,
                extra_tools=extra_tools,
                loaded_tools=loaded_tools,
                fallback_system=fallback_system,
            )
        except (BudgetExceeded, QuotaExhausted):
            raise
        except Exception:  # the caller has a friendly fallback
            logger.warning("forced final answer failed", exc_info=True)
            return ""
        return (response.choices[0].message.content or "").strip()

    async def _public_rewrite(
        self,
        messages: list[dict[str, Any]],
        answer: str,
        matched: str,
        *,
        user_id: str,
        is_user_identity: bool,
        is_owner: bool,
        fallback_system: str | None = None,
    ) -> str:
        """One tools-off retry of a public answer that described the bot's setup.

        Returns "" when the retry fails; the caller then falls back to the veto.
        """
        retry = list(messages)
        retry.append({"role": "assistant", "content": answer})
        retry.append(
            {"role": "user", "content": PUBLIC_REWRITE_NUDGE.format(matched=matched)}
        )
        try:
            response, _ = await self._chat(
                retry,
                tools=False,
                user_id=user_id,
                is_user_identity=is_user_identity,
                is_owner=is_owner,
                fallback_system=fallback_system,
            )
        except (BudgetExceeded, QuotaExhausted):
            return ""
        except Exception:  # noqa: BLE001 - the veto line is the fallback
            logger.warning("public rewrite failed", exc_info=True)
            return ""
        return (response.choices[0].message.content or "").strip()

    async def _dm_vetoed_answer(
        self, user_id: str, channel_id: str | None, answer: str
    ) -> bool:
        """DM the owner/admin an answer that was kept out of a public channel."""
        client = self.client
        if client is None or not user_id:
            return False
        where = f"<#{channel_id}>" if channel_id else "a public channel"
        text = f"from {where}, kept out of there since it's about my setup:\n\n{answer}"
        try:
            opened = await client.conversations_open(users=user_id)
            channel = (opened.get("channel") or {}).get("id") or user_id
            delivered = await post(client, channel, text, unfurl_links=False)
            if delivered is None:
                return False
        except Exception as exc:  # noqa: BLE001 - fall back to the plain veto line
            logger.warning("public veto: dm to %s failed: %s", user_id, exc)
            return False
        return True

    async def complete(
        self,
        *,
        system: str,
        text: str,
        max_tokens: int | None = None,
        temperature: float = 0.5,
        user_id: str | None = None,
        strict: bool = False,
        detailed_errors: bool = False,
    ) -> str:
        """One-shot completion with no tools or persisted history.

        By default a failure comes back as a friendly sentence, which is right
        for text a person reads. ``strict=True`` raises instead, for helpers
        whose output feeds another model: an error sentence there reads as a
        real summary and turns into a confident wrong answer.
        """
        if not self.settings.ai_enabled:
            return "my ai brain isn't configured yet."
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": text[: self.settings.ai_max_context_chars]},
        ]
        try:
            response, provider = await self._chat(
                messages,
                tools=False,
                temperature=temperature,
                max_tokens=max_tokens or self.settings.ai_max_tokens,
                user_id=user_id,
            )
            raw = (response.choices[0].message.content or "").strip()
            if provider == "fallback" and raw:
                raw = f"{raw}\n\n{self._fallback_footer(self._current_fallback_kind())}"
            formatted = format_mrkdwn(raw)
            if strict and not formatted:
                raise RuntimeError("empty response")
            return formatted or "i blanked. try again?"
        except BudgetExceeded as exc:
            logger.warning("ai budget exhausted: %s", exc)
            if strict:
                raise
            return _budget_text(exc)
        except Exception as exc:
            if strict:
                logger.warning("one-shot completion failed: %s", redact_error(str(exc), 160))
                raise
            logger.exception("one-shot completion failed")
            return self._friendly_error(exc, detailed=detailed_errors)

    def _model_settings(self) -> tuple[str, str | None, str, str | None]:
        """Models can be overridden at runtime with /nugget config; env is the fallback."""

        def runtime(key: str, default: str | None) -> str | None:
            value = self.db.kv_get(f"config:{key}") if self.db else None
            return value if value else default

        return (
            runtime("ai_model", self.settings.ai_model) or self.settings.ai_model,
            runtime("ai_fallback_model", self.settings.ai_fallback_model),
            runtime("ai_assistant_model", self.settings.ai_assistant_model)
            or self.settings.ai_assistant_model,
            runtime("ai_assistant_fallback_model", self.settings.ai_assistant_fallback_model),
        )

    def _fast_model(self) -> str | None:
        value = self.db.kv_get("config:ai_assistant_fast_model") if self.db else None
        if not value:
            value = getattr(self.settings, "ai_assistant_fast_model", None)
        return value if isinstance(value, str) and value.strip() else None

    def _fast_fallback_model(self) -> str | None:
        value = (
            self.db.kv_get("config:ai_assistant_fast_fallback_model")
            if self.db
            else None
        )
        if not value:
            value = getattr(self.settings, "ai_assistant_fast_fallback_model", None)
        return value if isinstance(value, str) and value.strip() else None

    def _simple_chat(self, text: str, *, images: list[str] | None = None) -> bool:
        clean = (text or "").strip()
        if not clean or images or "[Voice message]" in clean:
            return False
        if len(clean) > 180 or clean.count("\n") > 2:
            return False
        if "http://" in clean or "https://" in clean or "`" in clean:
            return False
        if DATA_HINT_RE.search(clean) and not SMALL_TALK_RE.search(clean):
            return False
        if CODE_HINT_RE.search(clean) or SIMPLE_CHAT_RE.search(clean):
            return False
        return True

    def _code_model_settings(self) -> tuple[str | None, str | None]:
        def text(value: object) -> str | None:
            return value if isinstance(value, str) and value.strip() else None

        def runtime(key: str, default: object) -> str | None:
            value = self.db.kv_get(f"config:{key}") if self.db else None
            return text(value) or text(default)

        return (
            runtime("ai_code_model", self.settings.ai_code_model),
            runtime("ai_code_fallback_model", self.settings.ai_code_fallback_model),
        )

    def _models_for(
        self, is_user_identity: bool, *, code: bool = False, fast: bool = False
    ) -> list[str]:
        """Bot, Boi and tool-heavy turns can use different models."""
        bot_model, bot_fallback, assistant_model, assistant_fallback = self._model_settings()
        code_model, code_fallback = self._code_model_settings()
        fast_model = self._fast_model()
        fast_fallback = self._fast_fallback_model()
        if code and code_model:
            if is_user_identity:
                candidates = [
                    code_model,
                    code_fallback,
                    assistant_model,
                    assistant_fallback,
                    bot_model,
                    bot_fallback,
                ]
            else:
                candidates = [code_model, code_fallback, bot_model, bot_fallback]
        elif is_user_identity and fast and fast_model:
            candidates = [
                fast_model,
                fast_fallback,
                assistant_model,
                assistant_fallback,
                bot_model,
                bot_fallback,
            ]
        elif is_user_identity:
            candidates = [assistant_model, assistant_fallback, bot_model, bot_fallback]
        else:
            candidates = [bot_model, bot_fallback]
        models: list[str] = []
        for model in candidates:
            if model and model not in models:
                models.append(model)
        return models or [bot_model]

    def _fallback(self) -> tuple[ChatClient, FallbackProvider] | None:
        provider = fallback_provider(self.settings, self.db)
        if provider is None:
            return None
        signature = (provider.base_url, provider.api_key, provider.provider)
        if self._fallback_client is None or self._fallback_sig != signature:
            self._fallback_client = make_chat_client(
                provider=provider.provider,
                base_url=provider.base_url,
                api_key=provider.api_key,
                timeout=60.0,
                max_retries=1,
            )
            self._fallback_sig = signature
        return self._fallback_client, provider

    def _current_fallback_kind(self) -> str:
        if not self._tracks_hackclub_quota():
            return KIND_UNKNOWN
        _, kind = primary_status(self.db)
        return kind or KIND_UNKNOWN

    def _fallback_footer(self, kind: str) -> str:
        if not self._tracks_hackclub_quota():
            return "_(main ai unavailable · fallback ai · retrying automatically)_"
        if kind == KIND_DAILY:
            return "_(my hack club ai daily budget is empty · fallback ai · resets 00:00 UTC)_"
        if kind == KIND_UPSTREAM:
            return "_(hack club ai upstream outage · fallback ai · retrying every 5m, no eta)_"
        return "_(hack club ai unavailable · fallback ai)_"

    async def _notify_quota_once(
        self, provider: FallbackProvider, kind: str
    ) -> None:
        if not self.db:
            return
        key = notice_key(kind)
        if self.db.kv_get(key):
            return
        self.db.kv_set(key, "1")
        models = ", ".join(f"`{inline_code(str(model))}`" for model in provider.models)
        tool_models = [
            model for model in provider.models if provider.supports_tools_for(model)
        ]
        tool_note = (
            "tool use is on for " + ", ".join(f"`{inline_code(str(model))}`" for model in tool_models)
            if tool_models
            else "tool use is off"
        )
        if kind == KIND_DAILY:
            text = (
                "hack club ai's daily budget is used up for today. "
                f"i'm on the fallback ({models}), so replies may be slower and "
                f"{tool_note}. it resets at 00:00 UTC. voice, images and memory "
                "search still need HCAI quota."
            )
        elif kind == KIND_UPSTREAM:
            text = (
                "hack club ai is having an upstream credits/billing problem — "
                "that's not your daily $3 quota. "
                f"i'm on the fallback ({models}) and will retry hacai automatically. "
                "voice, images and memory search still need HCAI quota."
            )
        else:
            text = (
                "hack club ai is unavailable right now. "
                f"i'm on the fallback ({models}) and will retry hacai automatically. "
                "voice, images and memory search still need HCAI quota."
            )
        try:
            await self.client.chat_postMessage(
                channel=self.settings.owner_user_id, text=text
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not send quota notice: %s", exc)

    async def _chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: bool,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        user_id: str | None = None,
        is_user_identity: bool = False,
        code: bool = False,
        fast: bool = False,
        is_owner: bool = True,
        ephemeral: bool = False,
        extra_tools: frozenset[str] = frozenset(),
        loaded_tools: frozenset[str] = frozenset(),
        allowed_tools: frozenset[str] | None = None,
        fallback_system: str | None = None,
    ) -> tuple[Any, str]:
        models = self._models_for(is_user_identity, code=code, fast=fast)

        kwargs: dict[str, Any] = {
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens or self.settings.ai_max_tokens,
        }
        if tools:
            if allowed_tools is not None:
                kwargs["tools"] = self.toolbox.definitions_named(allowed_tools)
            else:
                kwargs["tools"] = self.toolbox.definitions_for(
                    is_owner=is_owner,
                    ephemeral=ephemeral,
                    extra_tools=extra_tools,
                    loaded_tools=loaded_tools,
                )
            kwargs["tool_choice"] = "auto"

        # Check the budget once per call, not once per candidate model.
        if self.budget is not None:
            status = self.budget.status()
            if status.exhausted:
                raise BudgetExceeded(status)
            if user_id and self.budget.user_exhausted(user_id):
                raise BudgetExceeded(self.budget.user_status(user_id), scope="user")

        fallback = self._fallback()
        tracks_hcai = self._tracks_hackclub_quota()
        blocked, block_kind = primary_status(self.db) if tracks_hcai else (False, "")
        quota_error: Exception | None = None
        quota_kind = block_kind
        fallback_reason: Exception | None = None
        providers: list[tuple[str, ChatClient, list[str]]] = []
        if not blocked:
            providers.append(("primary", self._primary(), models))
        else:
            quota_error = RuntimeError(
                f"{self._primary_label()} unavailable ({block_kind or KIND_UNKNOWN})"
            )
            fallback_reason = quota_error
        if fallback is not None:
            providers.append(("fallback", fallback[0], list(fallback[1].models)))
        if not providers:
            raise QuotaExhausted(
                f"{self._primary_label()} is unavailable",
                kind=quota_kind or KIND_UNKNOWN,
            )

        last_error: Exception | None = None
        fallback_error: Exception | None = None
        for provider_name, client, provider_models in providers:
            if provider_name == "fallback" and fallback_reason is None:
                continue
            reason = {
                KIND_UPSTREAM: (
                    "Hack Club AI's upstream credits are empty; there is no ETA"
                ),
                KIND_DAILY: (
                    "the daily Hack Club AI quota is used up until 00:00 UTC"
                ),
            }.get(
                quota_kind,
                f"{self._primary_label()} is unavailable; there is no ETA",
            )
            for index, model in enumerate(provider_models):
                # The provider default applies, then this model's override wins.
                # A model with tools off gets the trimmed prompt and no tool defs.
                model_has_tools = bool(
                    tools
                    and (
                        provider_name != "fallback"
                        or (
                            fallback is not None
                            and fallback[1].supports_tools_for(model)
                        )
                    )
                )
                provider_kwargs = dict(kwargs)
                provider_messages = messages
                if provider_name == "fallback" and not model_has_tools:
                    provider_kwargs.pop("tools", None)
                    provider_kwargs.pop("tool_choice", None)
                    provider_messages = list(messages)
                    if fallback_system is not None and provider_messages:
                        provider_messages[0] = {
                            "role": "system",
                            "content": fallback_system,
                        }
                    provider_messages.append(
                        {
                            "role": "system",
                            "content": (
                                f"The primary ai is unavailable ({reason}). You are the "
                                "fallback model and have no tools. Answer briefly from the "
                                "context you already have. Do not claim to use tools. You "
                                "cannot inspect the repository, commit log, or live status; "
                                "do not claim or imply that you did. Configured fallback "
                                f"models: {', '.join(f'`{inline_code(str(item))}`' for item in provider_models)}. "
                                "If the owner asks to change tool access for one, tell them "
                                "to run `/nugget config ai_router_model_tools <model>` with a "
                                "bare model name; that turns tools on only for that model."
                            ),
                        }
                    )
                    provider_kwargs["messages"] = provider_messages
                provider_kwargs["messages"] = with_prompt_cache(
                    provider_kwargs["messages"], model
                )
                context_limit: int | None = None
                context_retried = False

                try:
                    try:
                        response = await client.chat.completions.create(
                            model=model, **provider_kwargs
                        )
                    except Exception as exc:
                        if not _context_limit_error(exc):
                            raise
                        context_limit = _context_window_limit(str(exc))
                        compact_kwargs = _compact_context_request(
                            provider_kwargs,
                            fallback_system=fallback_system,
                            limit=context_limit,
                        )
                        compact_kwargs["messages"] = with_prompt_cache(
                            compact_kwargs["messages"], model
                        )
                        context_retried = True
                        provider_kwargs = compact_kwargs
                        provider_messages = compact_kwargs["messages"]
                        logger.warning(
                            "model %s hit its context limit; retrying once with "
                            "%d messages, no tools and max_tokens=%s",
                            model,
                            len(provider_messages),
                            compact_kwargs.get("max_tokens"),
                        )
                        response = await client.chat.completions.create(
                            model=model, **compact_kwargs
                        )
                    message = response.choices[0].message
                    budget = int(provider_kwargs.get("max_tokens") or 0)
                    if (
                        _empty_from_length(response)
                        and 0 < budget < REASONING_RETRY_TOKENS
                    ):
                        retry_tokens = REASONING_RETRY_TOKENS
                        if context_retried:
                            retry_tokens = min(
                                REASONING_RETRY_TOKENS,
                                max(budget, CONTEXT_RETRY_MIN_THINK_TOKENS),
                            )
                            if context_limit is not None:
                                input_tokens = sum(
                                    _message_tokens(item) for item in provider_messages
                                )
                                headroom = (
                                    context_limit
                                    - input_tokens
                                    - CONTEXT_RETRY_RESERVE_TOKENS
                                )
                                retry_tokens = max(
                                    budget, min(retry_tokens, headroom)
                                )
                        if retry_tokens > budget:
                            # The same model with room to think beats a fallback
                            # that has the same habit (seen with flash + haiku).
                            self._record_usage(
                                model,
                                provider_messages,
                                message,
                                response,
                                user_id=user_id,
                            )
                            logger.info(
                                "model %s used all %d tokens without text; retrying with %d",
                                model,
                                budget,
                                retry_tokens,
                            )
                            retry_kwargs = dict(provider_kwargs)
                            retry_kwargs["max_tokens"] = retry_tokens
                            response = await client.chat.completions.create(
                                model=model, **retry_kwargs
                            )
                            message = response.choices[0].message
                    if index:
                        logger.info("ai answered with fallback model %s", model)
                    if provider_name == "fallback":
                        logger.warning(
                            "ai answered with %s fallback %s", provider_name, model
                        )
                    self._record_usage(
                        model,
                        provider_messages,
                        message,
                        response,
                        user_id=user_id,
                    )
                    if not (message.content or "").strip() and not (
                        message.tool_calls or []
                    ):
                        raise RuntimeError("empty response")
                    if provider_name == "primary":
                        if tracks_hcai:
                            was_outage = outage(self.db)
                            clear_cooldown(self.db)
                            if was_outage:
                                await notify_back(
                                    settings=self.settings,
                                    db=self.db,
                                    client=self.client,
                                )
                        return response, provider_name
                    if (
                        provider_name == "fallback"
                        and fallback is not None
                        and quota_error is not None
                        and tracks_hcai
                    ):
                        await self._notify_quota_once(fallback[1], quota_kind)
                    return response, provider_name
                except BudgetExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001 - provider errors are retried
                    last_error = exc
                    if provider_name == "fallback":
                        fallback_error = exc
                        logger.warning(
                            "fallback model %s failed: %s",
                            model,
                            redact_error(str(exc)),
                        )
                    kind = (
                        classify_quota_error(exc) if tracks_hcai else ""
                    )
                    if provider_name == "primary" and kind:
                        quota_error = exc
                        quota_kind = kind
                        fallback_reason = exc
                        mark_unavailable(self.db, kind, str(exc))
                        logger.warning(
                            "primary ai unavailable (%s): %s",
                            kind,
                            redact_error(str(exc), 160),
                        )
                        break
                    if (
                        provider_name == "primary"
                        and fallback is not None
                        and (is_transient_error(exc) or _context_limit_error(exc))
                    ):
                        # An alternate main provider (Anthropic, a router, ...)
                        # gets the same fallback courtesy as HCAI outages.
                        fallback_reason = fallback_reason or exc
                    if index + 1 < len(provider_models):
                        logger.warning(
                            "model %s failed (%s); trying fallback %s",
                            model,
                            redact_error(str(exc), 160),
                            provider_models[index + 1],
                        )
                        continue
                    break

        if quota_error is not None:
            raise QuotaExhausted(
                str(quota_error)[:160],
                str(fallback_error)[:160] if fallback_error else None,
                kind=quota_kind or KIND_UNKNOWN,
            )
        if fallback_reason is not None and fallback_error is not None:
            raise fallback_reason
        raise last_error or RuntimeError("no ai model configured")

    def _record_usage(self, model, messages, message, response, user_id: str | None = None) -> None:
        if self.budget is None:
            return
        usage = getattr(response, "usage", None)
        if usage is not None and getattr(usage, "prompt_tokens", None) is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            _log_prompt_cache(model, usage, prompt_tokens)
        else:
            prompt_tokens = estimate_tokens(
                "".join(str(item.get("content") or "") for item in messages)
            )
            completion_tokens = estimate_tokens((message.content or "") if message else "")
        self.budget.record(
            kind="chat",
            model=model,
            user_id=user_id or "",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    async def _location(
        self,
        channel_id: str | None,
        is_dm: bool,
        *,
        is_mpim: bool = False,
        client: AsyncWebClient | None = None,
    ) -> str:
        if is_dm:
            return "a direct message"
        if is_mpim:
            return "a group DM"
        if not channel_id:
            return "a slack channel"
        info = await channel_info(client or self.client, channel_id)
        if info:
            kind = "private channel" if info.get("is_private") else "channel"
            return f"the {kind} #{info.get('name')} (<#{channel_id}>)"
        return f"channel <#{channel_id}>"

    def _private_speaker(self, user_id: str) -> bool:
        """The owner, or an admin the owner made owner-equivalent."""
        if user_id == self.settings.owner_user_id:
            return True
        policy = getattr(self.settings, "private_access", None)
        return callable(policy) and policy(user_id) is True

    def _plain_error(self, exc: Exception) -> str:
        """What went wrong and what to do, with nothing about the setup."""
        lower = str(exc).lower()
        status = _error_status(exc)
        if isinstance(exc, QuotaExhausted):
            if exc.kind == KIND_DAILY:
                return "i'm out of ai budget for today. it resets at 00:00 UTC."
            return "my ai provider is down right now. try me again in a few minutes."
        if status != 401 and _image_input_error(lower):
            return "i couldn't open that image. try resending it as a png or jpeg."
        if _context_limit_error(exc):
            return "this conversation got too long for me. start a fresh thread and ask again."
        if status == 429 or "rate limit" in lower:
            return "i'm being rate limited. give it a minute and ask again."
        if "timeout" in lower or "timed out" in lower:
            return "that took too long and i gave up. try again, or ask for a smaller piece."
        return "something broke on my end, so that one didn't go through. try again in a bit."

    def _friendly_error(
        self, exc: Exception, model: str | None = None, *, detailed: bool = True
    ) -> str:
        if not detailed:
            return self._plain_error(exc)
        text = str(exc)
        lower = text.lower()
        status = _error_status(exc)
        if isinstance(exc, QuotaExhausted):
            kind = getattr(exc, "kind", KIND_UNKNOWN)
            if kind == KIND_DAILY:
                if exc.fallback:
                    return (
                        "hack club ai quota is empty for today, and the fallback "
                        "also failed. voice, images and memory search need hacai "
                        "quota. it resets at 00:00 UTC."
                    )
                return (
                    "hack club ai quota is empty for today. add a fallback endpoint "
                    "with `/nugget setup fallback`, or wait until 00:00 UTC. voice, "
                    "images and memory search need hacai quota."
                )
            if kind == KIND_UPSTREAM:
                if exc.fallback:
                    return (
                        "hack club ai is down because its upstream credits are empty "
                        "— that's on hacai's side, not your daily quota — and the "
                        "fallback also failed. voice, images and memory search need "
                        "hacai quota. i'll retry hacai automatically."
                    )
                return (
                    "hack club ai is down because its upstream credits are empty "
                    "(not your daily quota). add a fallback endpoint with "
                    "`/nugget setup fallback`; i'll retry hacai automatically. "
                    "voice, images and memory search need hacai quota."
                )
            if exc.fallback:
                return (
                    "hack club ai is unavailable right now, and the fallback also "
                    "failed. i'll retry hacai automatically. voice, images and "
                    "memory search need hacai quota."
                )
            return (
                "hack club ai is unavailable right now. add a fallback endpoint with "
                "`/nugget setup fallback`; i'll retry hacai automatically. voice, "
                "images and memory search need hacai quota."
            )
        if status != 401 and _image_input_error(lower):
            return (
                "i couldn't open that image. slack gave me something that isn't a "
                "picture (a login page, usually), so try resending it as a png or jpeg."
            )
        if _context_limit_error(exc):
            return "that conversation got too long for the model. try `/nugget forget` and ask again."
        if not self._tracks_hackclub_quota():
            if _auth_rejected(status, lower):
                return (
                    "my ai key got rejected. check AI_API_KEY, AI_BASE_URL and "
                    "AI_PROVIDER in my .env."
                )
            if "model" in lower and ("not found" in lower or "does not exist" in lower):
                return (
                    f"i couldn't find the model `{model or self.settings.ai_model}`. "
                    "check the model name for this provider."
                )
            if "rate limit" in lower or "429" in text:
                return "i'm being rate limited by the ai provider. give it a minute."
            if "overloaded" in lower or "529" in text:
                return "the ai provider is overloaded right now. try again in a bit."
            if "timeout" in lower or "timed out" in lower:
                return "the ai took too long to answer. try a shorter question or give it another go."
            if "tool" in lower:
                return (
                    "that model doesn't seem to support tool calling. try a "
                    "tool-capable model for this provider."
                )
            return f"my ai brain hiccuped: {redact_error(text, 300)}"
        if (
            "daily spending limit" in lower
            or "daily budget" in lower
            or "spending limit" in lower
        ):
            return "my hack club ai daily budget is used up. it resets at 00:00 UTC."
        if "402" in text or "payment required" in lower:
            return (
                "hack club ai is having a billing/credit problem upstream. "
                "voice, images and memory search need hacai quota. try again in a bit."
            )
        if "budget" in lower:
            return "my hack club ai daily budget is used up. it resets at 00:00 UTC."
        if _auth_rejected(status, lower):
            return "my ai key got rejected. check AI_API_KEY / AI_BASE_URL in my .env."
        if "model" in lower and ("not found" in lower or "does not exist" in lower):
            return f"i couldn't find the model `{model or self.settings.ai_model}`. check AI_MODEL."
        if "tool" in lower:
            return (
                "that model doesn't seem to support tool calling. try a tool-capable model "
                "(openai/gpt-oss-20b, qwen/qwen3-32b, etc.) in AI_MODEL."
            )
        if "rate limit" in lower or "429" in text:
            return "i'm being rate limited by the ai provider. give it a minute."
        if "timeout" in lower or "timed out" in lower:
            return "the ai took too long to answer. try a shorter question or give it another go."
        if "502" in text or "503" in text or "server error" in lower or "bad gateway" in lower:
            return "the ai provider is having a moment (upstream error). try again in a bit."
        if "context" in lower and ("length" in lower or "long" in lower):
            return "that conversation got too long for the model. try `/nugget forget` and ask again."
        if "empty response" in lower:
            return "the model returned nothing. try again, or ask a smaller question."
        return f"my ai brain hiccuped: {redact_error(text, 300)}"


def _budget_text(exc: BudgetExceeded) -> str:
    status = exc.status
    if exc.scope == "user":
        return (
            f"you've hit today's ai limit (${status.spent:.2f} of ${status.limit:.2f}). "
            "it resets at 00:00 UTC."
        )
    return (
        f"i've used up my ai budget for today (${status.spent:.2f} of ${status.limit:.2f}). "
        "it resets at 00:00 UTC."
    )


_IMAGE_PART_TYPES = {"image_url", "image", "input_image"}
_IMAGE_TOKENS = 1024


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                kind = part.get("type")
                if kind in {"text", "input_text"}:
                    parts.append(str(part.get("text") or ""))
                elif kind in _IMAGE_PART_TYPES:
                    parts.append("[image]")
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _tool_call_tokens(message: dict[str, Any]) -> int:
    calls = message.get("tool_calls")
    if not calls:
        return 0
    return estimate_tokens(json.dumps(calls, ensure_ascii=False, default=str))


def _message_tokens(message: dict[str, Any]) -> int:
    content = message.get("content")
    tokens = estimate_tokens(_content_text(content)) if content else 0
    if isinstance(content, list):
        tokens += _IMAGE_TOKENS * sum(
            1
            for part in content
            if isinstance(part, dict) and part.get("type") in _IMAGE_PART_TYPES
        )
    tokens += _tool_call_tokens(message)
    return max(1, tokens + 4)


def _message_groups(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split non-system messages into trimmable, API-valid groups.

    An assistant message with tool calls stays with its tool results; dropping
    half would leave an orphaned call or result.
    """
    groups: list[list[dict[str, Any]]] = []
    pending_tools: list[dict[str, Any]] | None = None
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "system":
            pending_tools = None
            continue
        if role == "tool":
            if pending_tools is not None:
                pending_tools.append(message)
            continue
        group = [message]
        groups.append(group)
        if role == "assistant" and message.get("tool_calls"):
            pending_tools = group
        else:
            pending_tools = None
    return groups


def _group_tokens(group: list[dict[str, Any]]) -> int:
    return sum(_message_tokens(message) for message in group)


def _truncate_content(content: Any, max_chars: int) -> Any:
    if max_chars <= 0:
        return ""
    if isinstance(content, str):
        if len(content) <= max_chars:
            return content
        return content[: max(0, max_chars - 1)] + "…"
    if isinstance(content, list):
        remaining = max_chars
        out: list[Any] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in {"text", "input_text"}:
                text = str(part.get("text") or "")
                if len(text) > remaining:
                    keep = max(0, remaining - 1)
                    text = text[:keep] + ("…" if remaining > 0 else "")
                if text:
                    out.append({**part, "text": text})
                    remaining = max(0, remaining - len(text))
            else:
                out.append(part)
        return out
    return content


def _trim_group(group: list[dict[str, Any]], max_tokens: int) -> list[dict[str, Any]]:
    """Trim a group's text into roughly ``max_tokens`` without breaking shape."""
    if max_tokens <= 0:
        return []
    if _group_tokens(group) <= max_tokens:
        return list(group)
    overhead = 4 * len(group)
    remaining = max(0, max_tokens - overhead)
    out: list[dict[str, Any]] = []
    for index, message in enumerate(group):
        left = len(group) - index
        share = remaining // left if left else 0
        content_tokens = max(
            0, _message_tokens(message) - 4 - _tool_call_tokens(message)
        )
        if content_tokens > share:
            message = {
                **message,
                "content": _truncate_content(message.get("content"), share * 4),
            }
        out.append(message)
        used = max(0, _message_tokens(message) - 4)
        remaining = max(0, remaining - used)
    return out


def _compact_context_request(
    kwargs: dict[str, Any],
    *,
    fallback_system: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """A smaller retry of a request whose model rejected it as too long.

    Removes tool schemas, replaces the full system prompt with the core prompt
    when one is supplied, keeps the newest complete conversation/tool groups
    within the model's stated context window, and lowers the output budget.
    """
    compact = dict(kwargs)
    compact.pop("tools", None)
    compact.pop("tool_choice", None)
    requested = int(kwargs.get("max_tokens") or 0)
    compact["max_tokens"] = (
        min(requested, CONTEXT_RETRY_MAX_TOKENS)
        if requested > 0
        else CONTEXT_RETRY_MAX_TOKENS
    )
    max_tokens = int(compact["max_tokens"])

    messages = [m for m in (kwargs.get("messages") or []) if isinstance(m, dict)]
    systems = [m for m in messages if m.get("role") == "system"]
    if systems and fallback_system is not None:
        systems = [{**systems[0], "content": fallback_system}, *systems[1:]]

    budget: int | None = None
    if limit is not None and limit > 0:
        reserve = max(CONTEXT_RETRY_RESERVE_TOKENS, limit // 20)
        budget = max(0, limit - max_tokens - reserve)
    remaining = (
        None
        if budget is None
        else max(0, budget - sum(_message_tokens(m) for m in systems))
    )

    kept: list[list[dict[str, Any]]] = []
    for group in reversed(_message_groups(messages)):
        tokens = _group_tokens(group)
        if remaining is None:
            # No limit was stated in the error: keep just the newest exchange.
            kept.append(group)
            break
        if tokens <= remaining:
            kept.append(group)
            remaining -= tokens
            continue
        if not kept:
            trimmed = _trim_group(group, remaining)
            if trimmed:
                kept.append(trimmed)
        break
    kept.reverse()
    compact["messages"] = systems + [
        message for group in kept for message in group
    ]
    return compact


def fit_history(
    history: list[dict[str, Any]], text: str, max_chars: int
) -> list[dict[str, Any]]:
    """Keep the newest turns that fit, so a long thread can't balloon input cost."""
    room = max(0, max_chars - len(text))
    kept: list[dict[str, Any]] = []
    for item in reversed(history):
        if item["role"] not in {"user", "assistant"}:
            continue
        content = (item["text"] or "").strip()
        if not content:
            continue
        uid = item.get("user_id")
        if uid and item["role"] == "user" and not content.startswith(f"<@{uid}>") and not content.startswith("<@"):
            content = f"<@{uid}>: {content}"
        if len(content) > room:
            break
        kept.append({"role": item["role"], "content": content})
        room -= len(content)
    kept.reverse()
    return kept


async def owner_label(client, user_id: str) -> str:
    user = await user_info(client, user_id)
    return display_name(user)


__all__ = [
    "Agent",
    "fit_history",
    "looks_like_pseudo_tool_call",
    "normalize_no_reply",
    "owner_label",
    "sync_prompt_digest",
    "tool_call_signature",
    "tzinfo",
    "wants_code_model",
]
