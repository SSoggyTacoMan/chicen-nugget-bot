"""One slash command, many subcommands.

Slack slash commands are workspace-global, so a bot that registers 24 of them
collides with everyone else's. Everything lives under ``/nugget`` instead:
``/nugget ping``, ``/nugget roll 2d6``, ``/nugget poll ...`` and so on.

The feature modules still own the handler functions; this module only decides
which one gets the command payload.
"""

from __future__ import annotations

import difflib

from bot.utils.text import inline_code
import re
from collections.abc import Awaitable, Callable

from bot.features.access import cmd_access, cmd_accesspanel, cmd_pending
from bot.features.bans import cmd_ban, cmd_bans, cmd_unban, is_banned
from bot.features.ai_tasks import cmd_task
from bot.features.anchors import cmd_anchor
from bot.features.ai_commands import (
    cmd_ask,
    cmd_forget,
    cmd_imagine,
    cmd_speak,
    cmd_summarize,
)
from bot.features.commands import (
    commands_for,
    cmd_accounts,
    cmd_boi,
    cmd_budget,
    cmd_cancel,
    cmd_choose,
    cmd_config,
    cmd_digest,
    cmd_emoji,
    cmd_flip,
    cmd_help,
    cmd_id,
    cmd_imageaccess,
    cmd_memory,
    cmd_ping,
    cmd_remind,
    cmd_reminders,
    cmd_roll,
    cmd_schedule,
    cmd_stats,
    cmd_status,
    cmd_storage,
    cmd_sysinfo,
    cmd_timer,
    cmd_todo,
    cmd_whois,
)
from bot.features.conduct import cmd_mute, cmd_report, cmd_unmute
from bot.features.dm_chats import (
    cmd_chat,
    cmd_chats,
    cmd_end,
    cmd_newchat,
    cmd_secret,
)
from bot.features.compact import cmd_compact
from bot.features.control import cmd_control
from bot.features.doctor import cmd_doctor
from bot.features.feedback import cmd_quality
from bot.features.games import cmd_game
from bot.features.help import cmd_faq, cmd_helpchannel
from bot.features.home import cmd_home
from bot.features.mcp import cmd_mcp
from bot.features.message_stats import cmd_messages
from bot.features.hackatime_watch import cmd_hackatime
from bot.features.morning import cmd_morning
from bot.features.news import cmd_news
from bot.features.sky import cmd_sky
from bot.features.weekly import cmd_weekly
from bot.features.wrapup import cmd_wrapup
from bot.features.snippets import cmd_snippet
from bot.features.ping_police import cmd_pingpolice
from bot.features.huddles import cmd_huddle
from bot.features.nuggets import cmd_8ball, cmd_nugget
from bot.features.polls import cmd_poll, cmd_pollclose
from bot.features.recaps import cmd_journal, cmd_recap
from bot.features.setup import cmd_setup
from bot.features.stop import cmd_stop
from bot.features.welcomer import cmd_pinggroup
from bot.slack_api import post_ephemeral

Handler = Callable[..., Awaitable[None]]

# subcommand -> handler. Keep aliases where a name is easy to mistype.
SUBCOMMANDS: dict[str, Handler] = {
    "help": cmd_help,
    "commands": cmd_help,
    "?": cmd_help,
    "accounts": cmd_accounts,
    "identities": cmd_accounts,
    "whoami": cmd_accounts,
    "boi": cmd_boi,
    "control": cmd_control,
    "ping": cmd_ping,
    "id": cmd_id,
    "whois": cmd_whois,
    "access": cmd_access,
    "accesspanel": cmd_accesspanel,
    "panel": cmd_accesspanel,
    "pending": cmd_pending,
    "reminder": cmd_remind,
    "remind": cmd_remind,
    "timer": cmd_timer,
    "alarm": cmd_timer,
    "schedule": cmd_schedule,
    "reminders": cmd_reminders,
    "cancel": cmd_cancel,
    "roll": cmd_roll,
    "dice": cmd_roll,
    "flip": cmd_flip,
    "coinflip": cmd_flip,
    "choose": cmd_choose,
    "pick": cmd_choose,
    "poll": cmd_poll,
    "pollclose": cmd_pollclose,
    "stats": cmd_stats,
    "status": cmd_status,
    "storage": cmd_storage,
    "disk": cmd_storage,
    "budget": cmd_budget,
    "digest": cmd_digest,
    "recap": cmd_recap,
    "journal": cmd_journal,
    "compact": cmd_compact,
    "ban": cmd_ban,
    "unban": cmd_unban,
    "bans": cmd_bans,
    "aitask": cmd_task,
    "aitasks": cmd_task,
    "scheduled": cmd_task,
    "journals": cmd_journal,
    "config": cmd_config,
    "settings": cmd_config,
    "setup": cmd_setup,
    "connect": cmd_setup,
    "integrations": cmd_setup,
    "todo": cmd_todo,
    "todos": cmd_todo,
    "task": cmd_todo,
    "tasks": cmd_todo,
    "sysinfo": cmd_sysinfo,
    "diagnostics": cmd_sysinfo,
    "sys": cmd_sysinfo,
    "doctor": cmd_doctor,
    "health": cmd_doctor,
    "ask": cmd_ask,
    "summarize": cmd_summarize,
    "summary": cmd_summarize,
    "forget": cmd_forget,
    "chats": cmd_chats,
    "chat": cmd_chat,
    "newchat": cmd_newchat,
    "secret": cmd_secret,
    "incognito": cmd_secret,
    "end": cmd_end,
    "memory": cmd_memory,
    "imagine": cmd_imagine,
    "huddle": cmd_huddle,
    "huddles": cmd_huddle,
    "speak": cmd_speak,
    "say": cmd_speak,
    "tts": cmd_speak,
    "imageaccess": cmd_imageaccess,
    "images": cmd_imageaccess,
    "emoji": cmd_emoji,
    "emojis": cmd_emoji,
    "export": cmd_emoji,
    "exportemoji": cmd_emoji,
    "emoji_export": cmd_emoji,
    "emoji-export": cmd_emoji,
    "stop": cmd_stop,
    "quality": cmd_quality,
    "faq": cmd_faq,
    "anchor": cmd_anchor,
    "home": cmd_home,
    "mcp": cmd_mcp,
    "messages": cmd_messages,
    "game": cmd_game,
    "games": cmd_game,
    "morning": cmd_morning,
    "sky": cmd_sky,
    "wrapup": cmd_wrapup,
    "weekly": cmd_weekly,
    "news": cmd_news,
    "hackatime_watch": cmd_hackatime,
    "wrap": cmd_wrapup,
    "messagestats": cmd_messages,
    "chatty": cmd_messages,
    "app": cmd_home,
    "anchors": cmd_anchor,
    "snippet": cmd_snippet,
    "snippets": cmd_snippet,
    "macro": cmd_snippet,
    "helpchannel": cmd_helpchannel,
    "helpchannels": cmd_helpchannel,
    "ratings": cmd_quality,
    "feedback": cmd_quality,
    "cancelrun": cmd_stop,
    "mute": cmd_mute,
    "optout": cmd_mute,
    "unmute": cmd_unmute,
    "optin": cmd_unmute,
    "report": cmd_report,
    "conduct": cmd_report,
    "pinggroup": cmd_pinggroup,
    "pingpolice": cmd_pingpolice,
    "ping-police": cmd_pingpolice,
    "pingcop": cmd_pingpolice,
    "pings": cmd_pinggroup,
    "fact": cmd_nugget,
    "facts": cmd_nugget,
    "nugget": cmd_nugget,
    "8ball": cmd_8ball,
    "eightball": cmd_8ball,
    "magic8ball": cmd_8ball,
}


def register(app) -> None:
    app.command("/nugget")(cmd_router)


def resolve(text: str | None) -> tuple[Handler | None, str]:
    """Return (handler, remaining text). Bare /nugget becomes a nugget fact."""
    raw = (text or "").strip()
    if not raw:
        return cmd_nugget, ""
    head, _, rest = raw.partition(" ")
    handler = SUBCOMMANDS.get(head.lower())
    if handler is None:
        return None, raw
    return handler, rest.strip()


# People type commands many ways in chat. These strips turn "nugget, start a
# secret chat about rust" into "secret about rust" without touching ordinary
# sentences that merely mention the bot.
_COMMAND_PREFIX_RE = re.compile(r"^(?:/nugget|nugget)\b\s*[:,]?\s*", re.IGNORECASE)
_FILLER_RE = re.compile(
    r"^(?:(?:please|pls|plz|hey|yo|ok|okay|the|a|an|my|i want to|i wanna|"
    r"i'?d like to|let'?s|let me|go ahead and|just)\s+)+",
    re.IGNORECASE,
)
_VERB_RE = re.compile(
    r"^(?:start|begin|open|create|make|do|run|use|set\s*up)\b[:,]?\s*",
    re.IGNORECASE,
)
_SECRET_CHAT_RE = re.compile(
    r"^(?:a\s+|an\s+|my\s+|the\s+)?secret\s+(?:chat|thread|conversation)\b[:,]?\s*",
    re.IGNORECASE,
)
_NEW_CHAT_TITLE_RE = re.compile(
    r"^(?:a\s+|an\s+|the\s+)?(?:new|another|fresh)\s+(?:chat|thread|conversation)\b[:,]?\s*",
    re.IGNORECASE,
)
_REMINDER_HEADS = frozenset({"remind", "reminder", "timer", "alarm", "schedule"})


def _fuzzy_head(token: str) -> str | None:
    """Correct a mistyped subcommand, but only for an explicit "nugget ..."."""
    token = token.lower()
    if len(token) < 4 or token in SUBCOMMANDS:
        return None
    matches = difflib.get_close_matches(token, SUBCOMMANDS.keys(), n=1, cutoff=0.8)
    return matches[0] if matches else None


def _tidy_reminder_text(rest: str) -> str:
    head, _, tail = rest.partition(" ")
    if head.lower() not in _REMINDER_HEADS or not tail:
        return rest
    tail = re.sub(r"^(?:(?:me|us|to|for)\s+)+", "", tail, flags=re.IGNORECASE)
    return f"{head} {tail}".strip()


def normalize_message_command(text: str | None, *, allow_bare: bool = False) -> str | None:
    """Turn a chat message into slash-command text, or None if it isn't one.

    ``allow_bare`` accepts messages that start straight with a subcommand,
    which is what a mention like "@nugget setup welcome" looks like after the
    mention is stripped.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    prefixed = _COMMAND_PREFIX_RE.match(raw)
    if prefixed:
        rest = raw[prefixed.end() :].strip()
    elif allow_bare:
        rest = raw
    else:
        return None
    if not rest:
        return ""

    setup_verb = False
    for _ in range(4):
        before = rest
        rest = _FILLER_RE.sub("", rest).strip()
        verb = _VERB_RE.match(rest)
        if verb and rest[verb.end() :].strip():
            setup_verb = "setup" in verb.group(0).lower().replace(" ", "")
            rest = rest[verb.end() :].strip()
        if rest == before:
            break

    if prefixed:
        head, _, tail = rest.partition(" ")
        corrected = _fuzzy_head(head)
        if corrected:
            rest = f"{corrected} {tail}".strip()

    secret_match = _SECRET_CHAT_RE.match(rest)
    if secret_match:
        rest = f"secret {rest[secret_match.end() :].strip()}".strip()
    else:
        new_chat = _NEW_CHAT_TITLE_RE.match(rest)
        if new_chat:
            rest = f"newchat {rest[new_chat.end() :].strip()}".strip()

    if setup_verb and not rest.lower().startswith(("setup", "connect", "integrations")):
        rest = f"setup {rest}".strip()

    bare_aliases = {"set up": "setup", "set-up": "setup", "set up welcome": "setup welcome"}
    rest = bare_aliases.get(rest.lower(), rest)

    rest = _tidy_reminder_text(rest)

    handler, remaining = resolve(rest)
    if handler is None:
        return None
    if handler is cmd_help and re.match(
        r"^(?:me|us|with|how|why|can|to|on|for|about)\b", remaining, re.IGNORECASE
    ):
        # "nugget help me debug this" is a request, not the help command.
        return None
    head = rest.partition(" ")[0].lower()
    return f"{head} {remaining}".strip()


class _AutoAck:
    """ack() stand-in for handlers reused outside the slash-command plumbing."""

    def __init__(self) -> None:
        self.called = False

    async def __call__(self, *args, **kwargs) -> None:
        self.called = True


async def run_command_text(
    text: str | None,
    *,
    client,
    user_id: str,
    channel_id: str,
    thread_ts: str | None = None,
    allow_bare: bool = True,
) -> tuple[bool, str]:
    """Run a nugget command from ordinary chat text.

    Returns ``(ran, canonical_text)``. Handlers post their own messages; this
    helper only builds a payload that looks like a slash command.
    """
    canonical = normalize_message_command(text, allow_bare=allow_bare)
    if not canonical:
        return False, ""
    handler, rest = resolve(canonical)
    if handler is None:
        return False, ""
    ack = _AutoAck()
    command = {
        "text": rest,
        "user_id": user_id,
        "channel_id": channel_id,
        "thread_ts": thread_ts or "",
        "trigger_id": "",
        "response_url": "",
        "channel_name": "directmessage",
        "team_id": "",
    }
    await handler(ack, command, client)
    return True, canonical


async def cmd_router(ack, command, client) -> None:
    if is_banned(command.get("user_id")):
        await ack()
        await post_ephemeral(
            client,
            command.get("channel_id") or command.get("user_id") or "",
            command.get("user_id") or "",
            "you're banned from using the bot. ask an admin if that's wrong.",
        )
        return
    handler, rest = resolve(command.get("text"))
    if handler is None:
        await ack()
        head = rest.split()[0]
        # Only suggest what the help would show this person.
        allowed = commands_for(command.get("user_id") or "")
        close = difflib.get_close_matches(
            head.lower(), [name for name in SUBCOMMANDS if name in allowed], n=1, cutoff=0.6
        )
        hint = f"did you mean `/nugget {close[0]}`?" if close else "`/nugget help` has the list."
        await post_ephemeral(
            client,
            command["channel_id"],
            command["user_id"],
            f"i don't have a `{inline_code(head[:40])}` command. {hint}",
        )
        return

    routed = dict(command)
    routed["text"] = rest
    # the feature handlers each call ack() themselves
    await handler(ack, routed, client)


__all__ = [
    "SUBCOMMANDS",
    "normalize_message_command",
    "register",
    "resolve",
    "run_command_text",
]
