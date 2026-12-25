"""Slash commands: help, ping, reminders, dice, choose, stats, digest, whois."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Any

from bot import ambient, emoji_export, image_access, integrations, nonai
from bot.ai.providers import fallback_provider
from bot.ai.quota import describe as quota_description
from bot.features import retention
from bot.features.stats import (
    build_digest,
    collect_system_diagnostics,
    format_stats,
    format_system_diagnostics,
    format_uptime,
)
from bot.identity import (
    assistant_name,
    read_profile_names,
    sync_profile_name,
)
from bot.reminders import confirmation_text, create_reminder, dm_target, reminder_line
from bot.runtime import runtime
from bot.slack_api import (
    all_channels,
    channel_info,
    clear_display_cache,
    post,
    post_ephemeral,
    user_info,
)
from bot.utils import dice
from bot.utils.text import (
    check_http_url,
    check_repo_url,
    display_name,
    escape_mrkdwn,
    extract_id,
    inline_code,
    redact_error,
)
from bot.utils.timeparse import parse_when
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

# These settings decide where the bot sends the owner's prompts or credentials.
# Admins are trusted with workspace settings, but not with redirecting the
# owner's mail, Mac bridge, GitHub pushes or AI traffic to their own endpoint.
SENSITIVE_CONFIG_KEYS = frozenset(
    {
        "ai_router_base_url",
        "ai_router_models",
        "ai_jev_fallback_models",
        "ai_router_model_tools",
        "ai_router_provider",
        "ai_router_supports_tools",
        "github_username",
        "google_client_id",
        "google_redirect_uri",
        "imap_host",
        "imap_port",
        "imap_user",
        "mac_bridge_url",
        "recap_channel_id",
        "recap_private_channel_id",
        "repo_url",
    }
)

# Settings whose value is prose (a welcome message, a city, a style, ...).
# The command parser must keep the whole argument tail for these; taking only
# the first token silently saved "Welcome" instead of "Welcome to #general!".
FREE_TEXT_CONFIG_KEYS = frozenset(
    {
        "ai_router_models",
        "ai_jev_fallback_models",
        "github_username",
        "holiday_country",
        "repo_url",
        "tts_style",
        "usergroup_id",
        "usergroup_prompt_text",
        "watch_urls",
        "weather_location",
        "welcome_dm",
        "welcome_message",
        "welcome_ping",
        "welcome_thread_text",
    }
)

# Settings that hold a single endpoint URL or a URL list. "off" clears them
# (storing the literal "false" would make request code treat it as a host).
_URL_CONFIG_KEYS = frozenset(
    {
        "ai_router_base_url",
        "google_redirect_uri",
        "mac_bridge_url",
        "repo_url",
        "watch_urls",
    }
)

_CLEAR_WORDS = frozenset(
    {"none", "off", "false", "no", "disable", "disabled", "0", "clear", "-"}
)

_background_tasks: set[asyncio.Task] = set()


def _private_access(user: str) -> bool:
    settings = runtime.settings
    policy = getattr(settings, "private_access", None)
    if callable(policy):
        try:
            return bool(policy(user))
        except Exception:  # noqa: BLE001 - a broken policy must fail closed
            return False
    return bool(
        getattr(settings, "admin_private_access", False)
        and getattr(settings, "is_admin", lambda _user: False)(user)
    )


HELP = """*{bot}: everything lives under `/nugget`*

*basics*
• `/nugget` - a random nugget fact · `/nugget 8ball <question>` - magic 8-ball
• `/nugget help` - this message
• `/nugget accounts` - explain the bot, Boi, your profile, and Jev
• `/nugget boi [name <new name>]` - owner: show or rename the Boi Slack account
• `/nugget control [create|set #channel|status|off]` - owner: private room with the bots
• `/nugget ping` - check I'm alive
• `/nugget stop` - cancel the reply I'm working on in this thread
• `/nugget messages [today|yesterday|YYYY-MM-DD]` - owner: your message count and 14-day average
• `/nugget morning` / `/nugget wrapup` / `/nugget sky` - owner: preview the optional DMs
• `/nugget game [tictactoe|connect4|hangman|wordle|mastermind|move|status|quit]` - owner: games in a DM
• `/nugget aitask [list|add|pause|resume|run|remove]` - owner: run a prompt as a real agent turn later
• `/nugget compact` - owner: replace a long DM/thread with a summary and keep the last 6 turns
• `/nugget weekly` - owner: preview the weekly journal recap
• `/nugget news` - owner: check Hack Club news now
• `/nugget hackatime_watch` - owner: check the Hackatime total
• `/nugget ban @user [90m|12h|7d|perm] [reason]` - admin: block someone from the bot
• `/nugget unban @user` / `/nugget bans` - admin: manage the ban list
• `/nugget quality [7d]` - admin: answer ratings, latency, spend and top tools
• `/nugget faq [list|add|remove|clear|import]` - admin: the FAQ used for help-channel first passes
• `/nugget helpchannel [list|add|remove]` - admin: enable the help first pass (`ask` or `suggest`)
• `/nugget snippet [list|add|remove]` - staff: canned replies, triggered with `?name`
• `/nugget pingpolice [list|add|off|on|remove|stats]` - staff: warn people while they type in a thread that pinged a user group
• `/nugget anchor [status|propose|approve|deny|on|off|repost|remove]` - admin: pinned channel guide with approvals
• `/nugget home` - refresh the App Home tab
• `/nugget mcp [list|add|token|refresh|tools|enable|disable|remove]` - owner: connect MCP servers
• `/nugget id` - show channel/user ids
• `/nugget whois @someone`

*fun*
• `/nugget roll 2d6+3` - dice (`d20`, `4d8-1`) · `/nugget flip` - coin flip
• `/nugget choose pizza | tacos | sushi` - pick one for you
• `/nugget poll "lunch?" "pizza" "tacos"` - run a quick poll (`/nugget pollclose <id>` to close)

*welcoming / access*
• `/nugget access` - request tier 2 access
• `/nugget pending` - admin: list pending requests
• `/nugget accesspanel` - admin: post/update the access panel
• `/nugget pinggroup [join|leave|panel]` - manage the ping group

*setup*
• `/nugget setup` - connect Google, Mac, GitHub, email, or your Slack profile
• `/nugget setup status` - see what is connected
• `/nugget setup disconnect <name>` - remove stored credentials

*reminders*
• `/nugget reminder 10m stretch` - DM reminder
• `/nugget timer 10m stretch` - countdown timer
• `/nugget alarm daily 07:30 wake up` - daily alarm
• `/nugget reminder tomorrow 09:00 standup`
• `/nugget reminder #general daily 09:00 good morning` - admin only
• `/nugget reminder weekly mon 18:00 weekly recap`
• `/nugget reminders` - list yours (`/nugget reminders all` for admins)
• `/nugget cancel <id>`
• `/nugget schedule <#channel> <when> <text>` - admin scheduled message
• `/nugget recap` - admin: post the daily recap prompt now
• `/nugget journal [today|yesterday|YYYY-MM-DD|7d]` - owner: your stored recap journal

*ai / media*
• `/nugget ask <question>` - one-shot ai answer
• `/nugget emoji export :peak:` - download a custom emoji as a png (private)
• `/nugget emoji :peak: --bg white --size 512` - flatten a transparent png
• `/nugget chats` - your DM chats, one thread each
• `/nugget chat new [title]` (or `/nugget newchat`) - start a new DM chat
• `/nugget chat use <n>` - switch to an earlier chat
• `/nugget secret [title]` - unsaved, in-memory chat (web only)
• `/nugget end [--burn]` - end a secret chat, optionally delete my replies
• `/nugget summarize [n]` - ai catch-up for this channel
• `/nugget imagine <prompt> [--wide|--tall|--ratio 4:3]` - image generation
• `/nugget speak <text>` - generate a voice clip with qwen3 tts
• `/nugget huddle` - summarize the last huddle with slack ai notes
• `/nugget imageaccess [list|add @user|remove @user]` - admin: who may make images
• `/nugget budget` - admin: today's ai spend and limits
• `/nugget memory [status|search|backfill]` - admin: semantic memory
• `/nugget forget` - wipe stored ai memory for this chat (DM or channel)
• `/nugget forget 10` - DM: wipe the last 10 stored turns in this chat
• `/nugget forget everything about <topic>` - wipe matching notes and turns (owner: every saved chat)
• `/nugget forget all` - wipe every DM chat in your DMs

*tasks*
• `/nugget todo` - list your pending tasks (`/nugget todo all` for all)
• `/nugget todo add <text>` - add a new task
• `/nugget todo done <id>` - complete a task
• `/nugget todo rm <id>` - remove a task

*conduct*
• `/nugget mute` - stop me replying to you until you unmute
• `/nugget unmute` - let me answer you again
• `/nugget mute here` - admin: quiet this channel/thread until someone @mentions me
• `/nugget unmute here` - admin: wake this channel/thread again
• `/nugget mute list` - admin: list quiet channels and threads
• `/nugget report [what happened]` - privately relay a conduct report to the owner and moderators

*developer & admin*
• `/nugget sysinfo` - admin: host diagnostics (RAM, CPU, disk, commit)
• `/nugget storage [prune]` - admin: data usage and retention cleanup
• `/nugget doctor` - admin: scopes, boi, ai, browser, sandbox, github, sqlite
• `/nugget config` - view or change runtime settings (recaps, tier2, admin_channel, welcomer, etc.)
• `/nugget stats` - admin workspace stats
• `/nugget digest` - admin: daily digest now

or just DM me / mention me and talk to my AI brain."""


# --------------------------------------------------------------------- basic
async def cmd_help(ack, command, client) -> None:
    await ack()
    await _say(
        client,
        command,
        HELP.format(bot=runtime.settings.bot_name),
        ephemeral=True,
    )


async def cmd_ping(ack, command, client) -> None:
    await ack()
    started = time.perf_counter()
    try:
        await client.auth_test()
    except Exception:  # noqa: BLE001 - still report something
        pass
    elapsed = (time.perf_counter() - started) * 1000
    settings = runtime.settings
    ai = f"on · `{inline_code(str(settings.ai_model))}`" if settings.ai_enabled else "off"
    await post(
        client,
        command["channel_id"],
        f":ping_pong: pong - {escape_mrkdwn(settings.bot_name)} is awake "
        f"({elapsed:.0f} ms api round trip, up {format_uptime(runtime.started_at)}). ai: {ai}",
    )


async def cmd_accounts(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    bot_id = runtime.bot_user_id or "unknown"
    user_id = runtime.user_id or "not configured"
    owner_id = settings.owner_user_id
    owner_posting = runtime.owner_client is not None
    watch_val = runtime.db.kv_get("config:watched_channel_ids") if runtime.db else None
    bot_model = (
        (runtime.db.kv_get("config:ai_model") if runtime.db else None)
        or settings.ai_model
    )
    assistant_model = (
        (runtime.db.kv_get("config:ai_assistant_model") if runtime.db else None)
        or settings.ai_assistant_model
    )
    if watch_val is not None:
        watched = "off" if not watch_val else ("every channel" if watch_val == "*" else watch_val)
    else:
        watched = (
            "off"
            if not settings.watched_channel_ids
            else ("every channel" if settings.watch_everywhere else ", ".join(sorted(settings.watched_channel_ids)))
        )
    lines = [
        "*account architecture*",
        "",
        f"• *Bot app* — {escape_mrkdwn(settings.bot_name)} (<@{bot_id}>) · `[APP]` · model `{inline_code(str(bot_model))}`",
        "  - the public/community face: slash commands, channel mentions, ambient replies, access panels, recaps.",
        "  - Jev decides whether unaddressed channel chatter is worth a reply. Jev is a gate model, not an account.",
        "",
        f"• *Boi* — {escape_mrkdwn(assistant_name(settings, runtime.db))} (<@{user_id}>) · `[USER]` · model `{inline_code(str(assistant_model))}`",
        "  - your personal DM operator: normal user account, typing indicators, reminders, notes, research, CI, code.",
        "  - Boi's own account has no `APP` badge. normal chat replies are delivered by the bot app under Boi's name, so those keep the app badge.",
        "  - Boi DMs and direct mentions do not go through Jev.",
        "  - rename it with `/nugget boi name <new name>`; `BOI_NAME` sets the default.",
        "",
        f"• *You* (<@{owner_id}>) — your own Slack profile",
        (
            "  - native posting: enabled with your own user token (no app badge)."
            if owner_posting
            else "  - posting in your name: the bot app shows your display name + avatar on a bot message (app badge)."
        ),
        "  - `as_user=true` adds a small \"Sent by\" line naming the identity that composed it; `signature=false` skips it only when asked.",
        "  - add your own user token with `/nugget setup slack` for a native post; Boi's token can never post as you.",
        "",
        "• *shared brain*: the bot app and Boi use the same code, SQLite memory, notes, tasks, and runtime config.",
        f"• *welcomer*: {escape_mrkdwn(watched)} (change with `/nugget config watched_channels #channel`).",
        "",
        "_Bot app for channels and community; Boi in DMs for personal operator work._",
    ]
    await _say(client, command, "\n".join(lines), ephemeral=True)


async def cmd_boi(ack, command, client) -> None:
    """Show or rename the Boi user account without touching the bot app."""
    await ack()
    settings = runtime.settings
    speaker = command.get("user_id") or ""
    if speaker != settings.owner_user_id:
        await _say(
            client,
            command,
            "only the owner can manage the Boi account.",
            ephemeral=True,
        )
        return

    raw = (command.get("text") or "").strip()
    head, _, rest = raw.partition(" ")
    action = (head or "status").lower()
    if action in {"show", "whoami"}:
        action = "status"
    if action not in {"status", "name", "rename", "set"}:
        await _say(
            client,
            command,
            "usage: `/nugget boi` or `/nugget boi name <new name>`.",
            ephemeral=True,
        )
        return

    desired = assistant_name(settings, runtime.db)
    default_name = assistant_name(settings)
    if runtime.user_client is None or not runtime.user_id:
        await _say(
            client,
            command,
            "Boi is not configured. add `SLACK_USER_TOKEN` (and its cookie for an "
            "`xoxc` session) on the server, then restart.",
            ephemeral=True,
        )
        return

    display, real = await read_profile_names(runtime.user_client, runtime.user_id)
    current = display or real or "unknown"

    if action == "status":
        lines = [
            "*Boi identity*",
            f"• slack account: <@{runtime.user_id}> · current name `{escape_mrkdwn(current)}`",
            f"• configured name: `{escape_mrkdwn(desired)}`",
            f"• bot app: `{escape_mrkdwn(settings.bot_name)}` (<@{runtime.bot_user_id or 'unknown'}>)",
            "• Boi's own account has no `APP` badge; normal chat replies are delivered by the bot app under Boi's name and keep the badge.",
            "• rename: `/nugget boi name <new name>` · reset: `/nugget boi name`",
        ]
        await _say(client, command, "\n".join(lines), ephemeral=True)
        return

    new_name = " ".join(rest.split()).strip().strip("\"'")[:80]
    new_name = new_name or default_name
    result = await sync_profile_name(
        runtime.user_client,
        runtime.user_id,
        desired=new_name,
        bot_name=settings.bot_name,
        db=runtime.db,
        force=True,
    )
    if result.error:
        await _say(
            client,
            command,
            f"couldn't rename the Boi account: {escape_mrkdwn(result.error)}",
            ephemeral=True,
        )
        return
    clear_display_cache(runtime.user_id)
    await _say(
        client,
        command,
        f"renamed the Boi account to *{escape_mrkdwn(new_name)}*. Slack can take a "
        "minute to show it everywhere. the bot app name is unchanged.",
        ephemeral=True,
    )


async def cmd_id(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    channel = command.get("channel_id")
    info = await channel_info(client, channel)
    name = f"#{info.get('name')}" if info else channel
    recap_val = runtime.db.kv_get("config:recaps") if runtime.db else None
    if recap_val is not None:
        recap_status = f"{recap_val} (override)"
    else:
        recap_status = str(settings.recaps_enabled).lower()

    watch_val = runtime.db.kv_get("config:watched_channel_ids") if runtime.db else None
    if watch_val is not None:
        watched_here = "*" in {p.strip() for p in watch_val.split(",") if p.strip()} or channel in {
            p.strip() for p in watch_val.split(",") if p.strip()
        }
    else:
        watched_here = settings.watches(channel)

    bot_model = (
        (runtime.db.kv_get("config:ai_model") if runtime.db else None)
        or settings.ai_model
    )
    boi_model = (
        (runtime.db.kv_get("config:ai_assistant_model") if runtime.db else None)
        or settings.ai_assistant_model
    )
    lines = [
        "*ids*",
        f"• channel: `{channel}` ({name})",
        f"• user: `{command.get('user_id')}`",
        f"• team: `{command.get('team_id')}`",
        f"• ai allowed here: `{str(settings.ai_allowed(channel)).lower()}`",
        f"• bot model: `{inline_code(str(bot_model))}` · Boi model: `{inline_code(str(boi_model))}`" if settings.ai_enabled else "• ai: `off`",
        f"• welcomer watches here: `{str(watched_here).lower()}`",
        f"• thread helper: `{str(settings.thread_helper).lower()}` · "
        f"ping guard: `{str(settings.usergroup_guard).lower()}`",
        f"• recaps: `{inline_code(str(recap_status))}`",
        f"• timezone: `{inline_code(str(settings.timezone))}`",
    ]
    from bot.features.access import access_channel_id, access_enabled
    if access_enabled():
        lines.append(f"• tier 2 channel: `{access_channel_id()}`")
    await _say(client, command, "\n".join(lines), ephemeral=True)


async def cmd_whois(ack, command, client) -> None:
    await ack()
    target = (command.get("text") or "").strip()
    user_id = extract_id(target, "@")
    if not user_id:
        user_id = command.get("user_id")
    user = await user_info(client, user_id)
    if not user:
        await _say(client, command, "couldn't find that user.", ephemeral=True)
        return
    profile = user.get("profile") or {}
    lines = [
        f"*{escape_mrkdwn(display_name(user))}* (<@{user.get('id')}>)",
        f"• id: `{inline_code(str(user.get('id') or ''))}`",
        f"• username: `{inline_code(str(user.get('name') or ''))}`",
        f"• title: {escape_mrkdwn(str(profile.get('title') or '-'))}",
        f"• timezone: `{inline_code(str(user.get('tz') or '-'))}` ({escape_mrkdwn(str(user.get('tz_label') or '-'))})",
        f"• bot: `{str(user.get('is_bot')).lower()}` · admin: `{str(user.get('is_admin')).lower()}`",
    ]
    await _say(client, command, "\n".join(lines), ephemeral=True)


# -------------------------------------------------------------------- emoji
async def cmd_emoji(ack, command, client) -> None:
    """Export a workspace or standard emoji as a downloadable png."""
    raw = (command.get("text") or "").strip()
    head, _, rest = raw.partition(" ")
    if head.lower() in {"export", "download", "get", "save", "png"}:
        raw = rest.strip()
    if not raw:
        await ack()
        await _say(client, command, _emoji_usage(), ephemeral=True)
        return

    try:
        options = emoji_export.parse_export_args(raw)
        emoji_export.parse_background(options.background)
    except emoji_export.EmojiExportError as exc:
        await ack()
        await _say(client, command, escape_mrkdwn(redact_error(str(exc), 200)), ephemeral=True)
        return
    if not options.names:
        await ack()
        await _say(client, command, _emoji_usage(), ephemeral=True)
        return

    names = options.names[:5]
    pretty = ", ".join(f":{name}:" for name in names)
    # An immediate ack is the "working" signal for a slash command: channels
    # don't have a message to react to.
    await ack(
        text=f":white_check_mark: exporting {pretty}…",
        response_type="ephemeral",
    )

    channel = command["channel_id"]
    user = command["user_id"]
    is_dm = channel.startswith("D")
    clients = [client, runtime.user_client, runtime.client]
    for name in names:
        try:
            artifact = await emoji_export.export_emoji(
                name,
                clients,
                size=options.size,
                background=options.background,
                team_id=runtime.team_id,
            )
            await emoji_export.deliver_export(
                client,
                artifact,
                channel=channel,
                user_id=user,
                is_dm=is_dm,
                thread_ts=command.get("thread_ts") or None,
                reaction_client=runtime.client if not is_dm else None,
            )
        except emoji_export.EmojiExportError as exc:
            await _say(
                client, command, f":x: {escape_mrkdwn(redact_error(str(exc)))}", ephemeral=not is_dm
            )
        except Exception:
            logger.exception("emoji export failed for %s", name)
            await _say(
                client,
                command,
                f":x: couldn't export `:{inline_code(str(name))}:`. check my logs?",
                ephemeral=not is_dm,
            )


def _emoji_usage() -> str:
    return (
        "usage: `/nugget emoji export :peak:` or `/nugget emoji :peak:`\n"
        "standard emoji work too: `/nugget emoji :bald_man:` or `/nugget emoji 🤫`\n"
        "optional: `--bg white|black|#101010`, `--size 512`, `--transparent`"
    )


# ----------------------------------------------------------------- reminders
async def cmd_remind(ack, command, client) -> None:
    await ack()
    await _create_reminder(client, command, require_channel=False)


async def cmd_schedule(ack, command, client) -> None:
    await ack()
    if not runtime.settings.is_admin(command.get("user_id")):
        await _say(client, command, "only admins can schedule channel messages.", ephemeral=True)
        return
    await _create_reminder(client, command, require_channel=True)


async def _create_reminder(client, command: dict[str, Any], *, require_channel: bool) -> None:
    settings = runtime.settings
    raw = (command.get("text") or "").strip()
    user_id = command.get("user_id")
    if not raw:
        await _usage_reminder(client, command)
        return

    target, rest = await _extract_target(client, raw)
    if target is None:
        await _usage_reminder(client, command)
        return
    if require_channel and target == "dm":
        await _say(
            client,
            command,
            "usage: `/schedule <#channel> <when> <text>` - I need a channel to post in.",
            ephemeral=True,
        )
        return
    if target == "dm":
        target_value = dm_target(user_id)
    else:
        if not settings.is_admin(user_id):
            await _say(client, command, "only admins can schedule channel reminders.", ephemeral=True)
            return
        target_value = target

    parsed = parse_when(rest, tz=tzinfo())
    if not parsed:
        await _say(
            client,
            command,
            "couldn't read the time. try `10m`, `tomorrow 09:00`, `daily 08:30`, "
            "`weekly mon 18:00`, or `in 2h`.",
            ephemeral=True,
        )
        return

    reminder = create_reminder(
        runtime.db,
        settings,
        user_id=user_id,
        target=target_value,
        parsed=parsed,
        text=parsed.rest,
        tz=tzinfo(),
    )
    if not reminder:
        await _say(
            client,
            command,
            "you've hit your reminder limit; cancel some first.",
            ephemeral=True,
        )
        return
    await _say(client, command, confirmation_text(reminder, tzinfo(), target_value), ephemeral=True)


async def _extract_target(client, text: str) -> tuple[str | None, str]:
    """Returns (channel_id | "dm" | None, remaining_text)."""
    match = re.match(r"^<#([A-Z0-9]+)(?:\|[^>]+)?>\s*", text)
    if match:
        return match.group(1), text[match.end() :]
    match = re.match(r"^#([a-zA-Z0-9_-]+)\s+", text)
    if match:
        needle = match.group(1).lower()
        for channel in await all_channels(client):
            if str(channel.get("name", "")).lower() == needle:
                return channel.get("id"), text[match.end() :]
        return None, text
    match = re.match(r"^(?:dm|me)\s+", text, re.IGNORECASE)
    if match:
        return "dm", text[match.end() :]
    return "dm", text


async def _usage_reminder(client, command) -> None:
    await _say(
        client,
        command,
        "usage: `/reminder <when> <text>` or `/reminder <#channel> <when> <text>`\n"
        "examples: `/reminder 10m stretch`, `/reminder tomorrow 09:00 standup`, "
        "`/reminder #general daily 09:00 good morning`",
        ephemeral=True,
    )


async def cmd_reminders(ack, command, client) -> None:
    await ack()
    text = (command.get("text") or "").strip().lower()
    user_id = command.get("user_id")
    show_all = text in {"all", "everything"} and runtime.settings.is_admin(user_id)
    rows = runtime.db.list_reminders(None if show_all else user_id)
    if not rows:
        await _say(client, command, "you have no active reminders.", ephemeral=True)
        return
    tz = tzinfo()
    lines = ["*active reminders*"]
    lines.extend(reminder_line(row, tz) for row in rows[:30])
    if len(rows) > 30:
        lines.append(f"...and {len(rows) - 30} more")
    await _say(client, command, "\n".join(lines), ephemeral=True)


async def cmd_cancel(ack, command, client) -> None:
    await ack()
    raw = (command.get("text") or "").strip().lstrip("#")
    if not raw.isdigit():
        await _say(client, command, "usage: `/cancel <reminder-id>`", ephemeral=True)
        return
    reminder_id = int(raw)
    reminder = runtime.db.reminder(reminder_id)
    if not reminder:
        await _say(client, command, f"no reminder `#{reminder_id}`.", ephemeral=True)
        return
    if not (runtime.settings.is_admin(command.get("user_id")) or reminder["user_id"] == command.get("user_id")):
        await _say(client, command, "that reminder belongs to someone else.", ephemeral=True)
        return
    if reminder["done"]:
        await _say(client, command, f"reminder `#{reminder_id}` is already done.", ephemeral=True)
        return
    runtime.db.cancel_reminder(reminder_id)
    await _say(client, command, f"cancelled reminder `#{reminder_id}`.", ephemeral=True)


# ---------------------------------------------------------------------- fun
async def cmd_roll(ack, command, client) -> None:
    await ack()
    notation = (command.get("text") or "d20").strip()
    result = dice.roll(notation)
    if not result:
        await _say(
            client,
            command,
            "invalid dice notation. try `d20`, `2d6+3`, `4d8-1` or `coin`.",
            ephemeral=True,
        )
        return
    if notation.lower() in {"coin", "coinflip", "flip", "d2", "1d2"}:
        side = "heads" if result.total == 1 else "tails"
        await post(
            client,
            command["channel_id"],
            f"<@{command['user_id']}> flipped a coin: *{side}* :coin:",
        )
        return
    await post(
        client,
        command["channel_id"],
        f"<@{command['user_id']}> rolled *{result.notation}*: {result.breakdown} = *{result.total}*",
    )


async def cmd_choose(ack, command, client) -> None:
    await ack()
    raw = command.get("text") or ""
    options = [item.strip() for item in re.split(r"[|\n]+", raw) if item.strip()]
    if len(options) < 2:
        options = [item.strip() for item in raw.split(",") if item.strip()]
    if len(options) < 2:
        await _say(client, command, "usage: `/choose pizza | tacos | sushi`", ephemeral=True)
        return
    choice = random.choice(options)
    await post(client, command["channel_id"], f"<@{command['user_id']}> I pick: *{escape_mrkdwn(choice)}*")


# -------------------------------------------------------------------- admin
async def cmd_stats(ack, command, client) -> None:
    await ack()
    if not runtime.settings.is_admin(command.get("user_id")):
        await _say(client, command, "only admins can see workspace stats.", ephemeral=True)
        return
    await _say(client, command, format_stats(runtime.db.stats()), ephemeral=True)


async def cmd_budget(ack, command, client) -> None:
    await ack()
    settings = runtime.settings
    user = command.get("user_id")
    if not settings.is_admin(user):
        await _say(client, command, "only admins can see ai usage.", ephemeral=True)
        return
    budget = runtime.budget
    if budget is None:
        await _say(client, command, "ai is off, so there's no usage to show.", ephemeral=True)
        return

    status = budget.status()
    mine = budget.user_status(user)
    my_limit = "unlimited" if mine.limit <= 0 else f"${mine.limit:.2f}"
    workspace_stop = (
        f"${settings.ai_daily_budget_usd:.2f}/day" if settings.ai_daily_budget_usd > 0 else "off"
    )
    lines = [
        "*ai usage - today (UTC)*",
        f"• you: *${mine.spent:.4f}* · *{mine.calls}* calls · limit *{my_limit}*",
        f"• workspace: *${status.spent:.4f}* · *{status.calls}* calls",
        "• resets at 00:00 UTC",
        "",
        "*limits*",
        f"• per user: *${settings.ai_user_daily_budget_usd:.2f}/day* (owner exempt)",
        f"• bot-wide stop: *{workspace_stop}* · hack club ai enforces the account cap",
        f"• requests: *{settings.ai_rate_limit_per_minute or 'off'}* per user/min · "
        f"*{settings.ai_global_rate_limit_per_minute or 'off'}* workspace/min",
        f"• context: *{settings.ai_max_context_chars:,}* chars per request",
        f"• models: `{inline_code(str(settings.ai_model))}` → `{inline_code(str(settings.ai_fallback_model or 'no fallback'))}`",
    ]
    router = fallback_provider(settings, runtime.db)
    router_models = (
        ", ".join(f"`{inline_code(str(model))}`" for model in router.models)
        if router
        else "not configured"
    )
    if router:
        from bot.ai.providers import describe_provider

        router_models = f"{router_models} ({describe_provider(router.provider)})"
        tool_models = [model for model in router.models if router.supports_tools_for(model)]
        router_mode = (
            " · tools: " + ", ".join(f"`{inline_code(str(model))}`" for model in tool_models)
            if tool_models
            else " · tools off"
        )
    else:
        router_mode = ""
    hacai_state = quota_description(runtime.db)
    if hacai_state:
        lines.append(f"• *{hacai_state}* · fallback {router_models}{router_mode}")
    elif router:
        lines.append(f"• fallback ai: {router_models} ready{router_mode}")
    else:
        lines.append("• fallback ai: not configured (`/nugget setup fallback`)")
    try:
        from bot.ai.providers import jev_fallbacks

        if runtime.settings.ai_gate_enabled:
            jev_models = [m for _, _, m in jev_fallbacks(runtime.settings, runtime.db)]
            lines.append(
                "• jev fallback: " + ", ".join(f"`{inline_code(str(m))}`" for m in jev_models)
                if jev_models
                else "• jev fallback: off"
            )
    except Exception:  # noqa: BLE001 - status must not fail on a config read
        pass

    rows = runtime.db.ai_usage(status.day, user_id=user)
    if rows:
        lines.append("")
        lines.append("*your breakdown*")
        for row in rows[:8]:
            lines.append(
                f"• `{inline_code(str(row['kind']))}` · `{inline_code(str(row['model']))}`: {row['calls']} calls · "
                f"${row['cost_usd']:.4f}"
            )

    top = runtime.db.ai_usage_by_user(status.day, limit=5)
    if top:
        lines.append("")
        lines.append("*top users*")
        for row in top:
            lines.append(f"• <@{row['user_id']}>: *${row['cost_usd']:.4f}* · {row['calls']} calls")
    await _say(client, command, "\n".join(lines), ephemeral=True)


async def cmd_digest(ack, command, client) -> None:
    await ack()
    if not runtime.settings.is_admin(command.get("user_id")):
        await _say(client, command, "only admins can build the digest.", ephemeral=True)
        return
    await _say(client, command, build_digest(runtime.db, runtime.settings, tzinfo()), ephemeral=True)


async def cmd_config(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    if not (user == runtime.settings.owner_user_id or runtime.settings.is_admin(user)):
        await _say(client, command, "only admins can view or change bot settings.", ephemeral=True)
        return
    text = (command.get("text") or "").strip()
    parts = text.split()
    action = parts[0].lower() if parts else "list"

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
        "gag": "unsubscribe_gag",
        "unsubscribe": "unsubscribe_gag",
        "post_identity": "nonai_identity",
        "canned_identity": "nonai_identity",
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
        "welcomer": "welcomer",
        "ping_guard": "usergroup_guard",
        "pingguard": "usergroup_guard",
        "usergroup_guard_blacklist": "usergroup_guard_blocked",
        "ping_guard_blocked": "usergroup_guard_blocked",
        "usergroup_guard_groups": "usergroup_guard_groups",
        "usergroup_guard_whitelist": "usergroup_guard_groups",
        "ping_guard_groups": "usergroup_guard_groups",
        "ping_guard_whitelist": "usergroup_guard_groups",
        "thread_helper_blacklist": "thread_helper_blocked",
    }
    known_keys = [
        "recaps",
        "recap_channel_id",
        "recap_private_channel_id",
        "daily_digest",
        "personal_updates",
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
        "usergroup_guard",
        "usergroup_guard_blocked",
        "usergroup_guard_groups",
        "thread_helper",
        "thread_helper_blocked",
        "unsubscribe_gag",
        "nonai_identity",
        "thread_followups",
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

    if action in {"list", "show"} or not parts:
        lines = ["*bot runtime settings*"]
        secret_keys = integrations.SECRET_CONFIG_KEYS
        can_read_sensitive = _private_access(user)
        for k in known_keys:
            val = runtime.db.kv_get(f"config:{k}") if runtime.db else None
            if val is not None and k in secret_keys:
                status = integrations.mask_secret(val)
            elif val is not None and k in SENSITIVE_CONFIG_KEYS and not can_read_sensitive:
                status = "_(owner only)_"
            elif val is not None:
                status = f"`{inline_code(str(val))}`"
            else:
                status = "_(default)_"
            lines.append(f"• *{k}*: {status}")
        if runtime.db and hasattr(runtime.db, "kv_prefix"):
            for ok, ov in runtime.db.kv_prefix("config:recaps:"):
                cid = ok.removeprefix("config:recaps:")
                lines.append(f"• *recaps (<#{cid}>)*: `{inline_code(str(ov))}`")
        lines.append("\n_use `/nugget config <key> <value>` or `/nugget config reset <key>`_")
        await _say(client, command, "\n".join(lines), ephemeral=True)
        return

    if action == "reset":
        if len(parts) < 2:
            await _say(client, command, "usage: `/nugget config reset <key>`", ephemeral=True)
            return
        raw_key = parts[1].lower()
        key = key_aliases.get(raw_key, raw_key)
        if key not in known_keys:
            await _say(client, command, f"unknown setting `{inline_code(raw_key)}`. valid settings: {', '.join(known_keys)}", ephemeral=True)
            return
        if (
            key in SENSITIVE_CONFIG_KEYS
            or key in integrations.SECRET_CONFIG_KEYS
        ) and not _private_access(user):
            await _say(
                client,
                command,
                "that setting holds or routes owner credentials; only the owner can reset it.",
                ephemeral=True,
            )
            return
        if runtime.db:
            runtime.db.kv_del(f"config:{key}")
        if key == "recaps":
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
        await _say(client, command, f":white_check_mark: reset *{key}* to default.", ephemeral=True)
        return

    if action == "get":
        if len(parts) < 2:
            await _say(client, command, "usage: `/nugget config get <key>`", ephemeral=True)
            return
        raw_key = parts[1].lower()
        key = key_aliases.get(raw_key, raw_key)
        if key not in known_keys:
            await _say(client, command, f"unknown setting `{inline_code(raw_key)}`. valid settings: {', '.join(known_keys)}", ephemeral=True)
            return
        if key in SENSITIVE_CONFIG_KEYS and not _private_access(user):
            await _say(
                client,
                command,
                "that setting is owner-only because it controls where prompts or credentials go.",
                ephemeral=True,
            )
            return
        val = runtime.db.kv_get(f"config:{key}") if runtime.db else None
        if val is not None and key in integrations.SECRET_CONFIG_KEYS:
            status = integrations.mask_secret(val)
        else:
            status = f"`{inline_code(str(val))}`" if val is not None else "_(default)_"
        await _say(client, command, f"• *{key}*: {status}", ephemeral=True)
        return

    if action == "set":
        if len(parts) < 3:
            await _say(client, command, "usage: `/nugget config set <key> <value>`", ephemeral=True)
            return
        raw_key, raw_val = parts[1].lower(), parts[2]
    else:
        if len(parts) < 2:
            await _say(client, command, "usage: `/nugget config <key> <value>`", ephemeral=True)
            return
        raw_key, raw_val = parts[0].lower(), parts[1]

    key = key_aliases.get(raw_key, raw_key)
    if key in FREE_TEXT_CONFIG_KEYS or key in {
        "ai_router_model_tools",
        "usergroup_guard_blocked",
        "usergroup_guard_groups",
        "thread_helper_blocked",
    }:
        # These values can contain spaces; keep the whole tail, not one token.
        tail = parts[2:] if action == "set" else parts[1:]
        raw_val = " ".join(tail).strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in "\"'":
            raw_val = raw_val[1:-1].strip()
    if key not in known_keys:
        await _say(client, command, f"unknown setting `{inline_code(raw_key)}`. valid settings: {', '.join(known_keys)}", ephemeral=True)
        return

    if key in SENSITIVE_CONFIG_KEYS and not _private_access(user):
        await _say(
            client,
            command,
            "that setting controls where owner prompts or credentials go; "
            "only the owner can change it.",
            ephemeral=True,
        )
        return

    if key in integrations.SECRET_CONFIG_KEYS:
        await _say(
            client,
            command,
            "secrets can't be set in chat. "
            f"use `/nugget setup {integrations.secret_setup_target(key)}`.",
            ephemeral=True,
        )
        return

    # Per-channel recap toggle: /nugget config recaps <channel> off/on
    if key == "recaps" and len(parts) >= 3:
        target_part = parts[1] if action != "set" else parts[2]
        toggle_part = parts[2] if action != "set" else (parts[3] if len(parts) > 3 else "false")
        m_chan = re.search(r"[CG][A-Z0-9]{8,}", target_part, re.IGNORECASE)
        chan_id = m_chan.group(0).upper() if m_chan else target_part.strip("#")
        chan_toggle = "false" if toggle_part.lower() in {"off", "false", "no", "disable", "disabled", "0"} else "true"
        if runtime.db:
            runtime.db.kv_set(f"config:recaps:{chan_id}", chan_toggle)
            try:
                from bot.features import scheduler
                scheduler._ensure_recap_jobs()
            except Exception:
                pass
        action_word = "disabled" if chan_toggle == "false" else "enabled"
        await _say(client, command, f":white_check_mark: daily recaps {action_word} for <#{chan_id}>.", ephemeral=True)
        return

    val_lower = raw_val.lower()
    tool_matches: tuple[str, ...] = ()
    if key == "watched_channel_ids":
        if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
            norm = ""
        elif val_lower in {"all", "*", "everywhere"}:
            norm = "*"
        else:
            tokens = [part for part in re.split(r"[\s,]+", raw_val) if part]
            by_name: dict[str, str] = {}
            if any(not re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE) for part in tokens):
                by_name = {
                    (channel.get("name") or "").lower(): channel["id"]
                    for channel in await all_channels(client)
                    if channel.get("id") and channel.get("name")
                }
            resolved: list[str] = []
            for part in tokens:
                match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                channel_id = (
                    match.group(0).upper()
                    if match
                    else by_name.get(part.lstrip("#").lower())
                )
                if channel_id and channel_id not in resolved:
                    resolved.append(channel_id)
            if not resolved:
                await _say(
                    client,
                    command,
                    f"could not resolve any channels in `{inline_code(str(raw_val))}`. "
                    "use channel ids or names like `#welcome`.",
                    ephemeral=True,
                )
                return
            norm = ",".join(resolved)
    elif key == "ambient_channels":
        if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
            norm = ""
        elif val_lower in {"all", "*", "everywhere"}:
            norm = "*"
        else:
            tokens = [part for part in re.split(r"[\s,]+", raw_val) if part]
            by_name: dict[str, str] = {}
            if any(not re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE) for part in tokens):
                by_name = {
                    (channel.get("name") or "").lower(): channel["id"]
                    for channel in await all_channels(client)
                    if channel.get("id") and channel.get("name")
                }
            resolved_ambient: list[str] = []
            for part in tokens:
                match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                channel_id = (
                    match.group(0).upper()
                    if match
                    else by_name.get(part.lstrip("#").lower())
                )
                if channel_id and channel_id not in resolved_ambient:
                    resolved_ambient.append(channel_id)
            if not resolved_ambient:
                await _say(
                    client,
                    command,
                    f"could not resolve any channels in `{inline_code(str(raw_val))}`. "
                    "use channel ids or names like `#general`, `*` for everywhere, or `off`.",
                    ephemeral=True,
                )
                return
            norm = ",".join(resolved_ambient)
    elif key == "ambient_ai":
        if val_lower in {"off", "false", "no", "disable", "disabled", "0"}:
            norm = "false"
        elif val_lower in {"on", "true", "yes", "enable", "enabled", "1"}:
            norm = "true"
        else:
            await _say(
                client,
                command,
                "ambient is `on` or `off`. to allow only certain channels, use "
                "`/nugget config ambient_channels #general,#random`.",
                ephemeral=True,
            )
            return
    elif key == "unsubscribe_gag":
        norm = nonai.normalize_gag(raw_val) or ""
        if not norm:
            await _say(
                client,
                command,
                "the gag is `follow` (only where ambient is allowed), `on` or `off`.",
                ephemeral=True,
            )
            return
    elif key == "nonai_identity":
        norm = nonai.normalize_identity(raw_val) or ""
        if not norm:
            await _say(
                client,
                command,
                "canned posts appear as `bot` (the app) or `boi`.",
                ephemeral=True,
            )
            return
    elif key == "admin_channel_id":
        if val_lower in {"dm", "dms", "none", "off", "false", "no", "disable", "disabled", "0"}:
            norm = "dm"
        else:
            m = re.search(r"[CG][A-Z0-9]{8,}", raw_val, re.IGNORECASE)
            norm = m.group(0).upper() if m else raw_val.strip("#")
    elif key in {"usergroup_guard", "thread_helper"}:
        if val_lower in {"follow", "ambient", "whitelist", "default"}:
            norm = "follow"
        elif val_lower in {"off", "false", "no", "disable", "disabled", "0"}:
            norm = "false"
        elif val_lower in {"on", "true", "yes", "enable", "enabled", "1", "all", "*", "everywhere"}:
            norm = "true"
        else:
            await _say(
                client,
                command,
                f"`{key}` is `follow` (only ambient channels), `on` (every channel) or `off`. "
                f"block channels with `/nugget config {key}_blocked #channel`.",
                ephemeral=True,
            )
            return
    elif key in {"auto_join_channels", "usergroup_guard_blocked", "thread_helper_blocked"}:
        if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear"}:
            norm = ""
        else:
            tokens = [part for part in re.split(r"[\s,]+", raw_val) if part]
            by_name: dict[str, str] = {}
            if any(not re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE) for part in tokens):
                by_name = {
                    (channel.get("name") or "").lower(): channel["id"]
                    for channel in await all_channels(client)
                    if channel.get("id") and channel.get("name")
                }
            resolved_auto: list[str] = []
            unknown: list[str] = []
            for part in tokens:
                match = re.search(r"[CG][A-Z0-9]{8,}", part, re.IGNORECASE)
                channel_id = (
                    match.group(0).upper()
                    if match
                    else by_name.get(part.lstrip("#").lower())
                )
                if not channel_id:
                    unknown.append(part)
                elif channel_id not in resolved_auto:
                    resolved_auto.append(channel_id)
            if unknown or not resolved_auto:
                # Never replace the list because of a typo: that would quietly
                # drop every channel already on it.
                missing = ", ".join(f"`{inline_code(str(part))}`" for part in unknown) or "nothing"
                await _say(
                    client,
                    command,
                    f"couldn't find {missing}, so `{key}` is unchanged. "
                    f"use `/nugget config {key} clear` to empty it.",
                    ephemeral=True,
                )
                return
            norm = ",".join(resolved_auto)
    elif key == "usergroup_guard_groups":
        if val_lower in {
            "none", "off", "false", "no", "disable", "disabled", "0",
            "clear", "all", "*", "any", "every", "everyone",
        }:
            norm = ""
        else:
            from bot.features import spawn

            tokens = [part for part in re.split(r"[\s,]+", raw_val) if part]
            resolved_groups: list[str] = []
            unknown: list[str] = []
            for part in tokens:
                mention = re.search(r"subteam\^([A-Z0-9]+)", part, re.IGNORECASE)
                if mention:
                    group_id = mention.group(1).upper()
                elif re.fullmatch(r"S[A-Z0-9]{6,}", part, re.IGNORECASE):
                    group_id = part.upper()
                else:
                    group, _error = await spawn.resolve_ping_group(client, part)
                    group_id = str((group or {}).get("id") or "").upper()
                if not group_id:
                    unknown.append(part)
                elif group_id not in resolved_groups:
                    resolved_groups.append(group_id)
            if unknown or not resolved_groups:
                missing = ", ".join(
                    f"`{inline_code(str(part))}`" for part in unknown
                ) or "nothing"
                await _say(
                    client,
                    command,
                    f"couldn't find {missing}, so `{key}` is unchanged. "
                    f"use `/nugget config {key} clear` to guard every ping group.",
                    ephemeral=True,
                )
                return
            norm = ",".join(resolved_groups)
    elif key in {"ai_provider", "ai_router_provider"}:
        from bot.ai.llm import PROVIDER_AUTO, normalize_provider

        provider = normalize_provider(raw_val)
        if provider == PROVIDER_AUTO and val_lower not in {"auto", "detect"}:
            await _say(
                client,
                command,
                "API style must be `auto`, `openai`, or `anthropic`.",
                ephemeral=True,
            )
            return
        norm = provider
    elif key == "ai_router_model_tools":
        from bot.ai.providers import (
            fallback_provider,
            normalize_tool_policy,
            only_tools_policy,
        )

        if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear", "-"}:
            norm = ""
        elif "=" in raw_val:
            norm = normalize_tool_policy(raw_val)
        else:
            # Natural wording ("deepseek 4.1 flash free") => only those models
            # get tools, everything else is off.
            provider = fallback_provider(runtime.settings, runtime.db)
            models = provider.models if provider else ()
            norm, tool_matches = only_tools_policy(raw_val, models)
            if not tool_matches:
                configured = ", ".join(f"`{inline_code(str(model))}`" for model in models) or "none"
                await _say(
                    client,
                    command,
                    f"couldn't match `{inline_code(str(raw_val))}` to a configured fallback model. "
                    f"configured: {configured}.",
                    ephemeral=True,
                )
                return
    elif key in {"ai_router_base_url", "mac_bridge_url", "google_redirect_uri"}:
        # Endpoint URLs get a scheme/host sanity check at set time so a typo
        # fails here instead of as a cryptic request error (or a key sent to
        # a non-web scheme). Plain http is fine for the local router; the Mac
        # bridge and the OAuth redirect allow it on loopback only.
        if val_lower in _CLEAR_WORDS:
            norm = ""
        else:
            err = check_http_url(
                raw_val,
                http_loopback_only=key in {"mac_bridge_url", "google_redirect_uri"},
            )
            if err:
                await _say(client, command, f"`{key}` {err}.", ephemeral=True)
                return
            norm = raw_val.strip()
    elif key == "watch_urls":
        if val_lower in _CLEAR_WORDS:
            norm = ""
        else:
            urls: list[str] = []
            bad = ""
            for token in re.split(r"[,\s]+", raw_val):
                if not token:
                    continue
                err = check_http_url(token, https_only=True)
                if err:
                    bad = f"`{inline_code(str(token))}` {err}"
                    break
                if token not in urls:
                    urls.append(token)
            if bad:
                await _say(
                    client,
                    command,
                    f"`watch_urls`: {bad}. use comma-separated https links.",
                    ephemeral=True,
                )
                return
            norm = ",".join(urls)
    elif key == "repo_url":
        if val_lower in _CLEAR_WORDS:
            norm = ""
        else:
            err = check_repo_url(raw_val)
            if err:
                await _say(client, command, f"`repo_url` {err}.", ephemeral=True)
                return
            norm = raw_val.strip()
    elif key in FREE_TEXT_CONFIG_KEYS:
        # Free-text settings: "off" means clear, not the word "false".
        norm = (
            ""
            if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0", "clear", "-"}
            else raw_val
        )
    elif key in {"recap_channel_id", "recap_private_channel_id"}:
        if val_lower in {"none", "off", "false", "no", "disable", "disabled", "0"}:
            norm = "none"
        else:
            m = re.search(r"[CG][A-Z0-9]{8,}", raw_val, re.IGNORECASE)
            norm = m.group(0).upper() if m else raw_val.strip("#")
    elif val_lower in {"off", "false", "no", "disable", "disabled", "0"}:
        norm = "false"
    elif val_lower in {"on", "true", "yes", "enable", "enabled", "1"}:
        norm = "true"
    else:
        if key == "access_channel_id":
            m = re.search(r"[CG][A-Z0-9]{8,}", raw_val, re.IGNORECASE)
            norm = m.group(0).upper() if m else raw_val.strip("#")
        else:
            norm = raw_val

    if runtime.db:
        runtime.db.kv_set(f"config:{key}", norm)

    if key == "watched_channel_ids":
        if not norm:
            msg = ":white_check_mark: welcomer disabled: watched channel list is empty."
        elif norm == "*":
            msg = ":white_check_mark: welcomer now watches every channel the bot is in."
        else:
            mentions = ", ".join(f"<#{cid}>" for cid in norm.split(",") if cid)
            msg = f":white_check_mark: welcomer now watches: {mentions}."
        await _say(client, command, msg, ephemeral=True)
        return

    if key == "usergroup_guard_groups":
        if not norm:
            msg = ":white_check_mark: ping guard now warns about threads that ping any user group."
        else:
            groups = ", ".join(
                f"<!subteam^{group_id}>" for group_id in norm.split(",") if group_id
            )
            msg = f":white_check_mark: ping guard now warns only about threads that ping: {groups}."
        await _say(client, command, msg, ephemeral=True)
        return

    if key in {"usergroup_guard", "thread_helper", "usergroup_guard_blocked", "thread_helper_blocked"}:
        from bot import channel_rules

        feature = key.removesuffix("_blocked")
        where = channel_rules.describe(runtime.settings, runtime.db, feature)
        await _say(client, command, f":white_check_mark: `{feature}` now acts in: {where}.", ephemeral=True)
        return

    if key == "auto_join_channels":
        if not norm:
            msg = ":white_check_mark: auto-join cleared: no channels will be joined on startup."
        else:
            mentions = ", ".join(f"<#{cid}>" for cid in norm.split(",") if cid)
            msg = f":white_check_mark: will auto-join: {mentions}."
        await _say(client, command, msg, ephemeral=True)
        return

    if key == "ambient_channels":
        # Choosing a whitelist is an explicit yes to ambient replies there.
        if norm and runtime.db:
            runtime.db.kv_set("config:ambient_ai", "true")
        if not norm:
            msg = (
                ":white_check_mark: ambient whitelist cleared: no unprompted replies "
                "anywhere. pings, DMs and threads i'm already in still work."
            )
        elif norm == "*":
            msg = ":white_check_mark: ambient replies enabled everywhere unprompted."
        else:
            mentions = ", ".join(f"<#{cid}>" for cid in norm.split(",") if cid)
            msg = f":white_check_mark: ambient replies enabled only in: {mentions}."
        await _say(client, command, msg, ephemeral=True)
        return

    if key == "ambient_ai":
        if norm == "false":
            msg = (
                ":white_check_mark: ambient replies off. i'll only answer pings, "
                "name calls, DMs and threads i'm already in."
            )
        else:
            msg = (
                ":white_check_mark: ambient replies on: "
                f"{ambient.describe(runtime.settings, runtime.db)}."
            )
        await _say(client, command, msg, ephemeral=True)
        return

    if key == "ai_router_model_tools" and tool_matches:
        names = ", ".join(f"`{inline_code(str(model))}`" for model in tool_matches)
        await _say(
            client,
            command,
            f":white_check_mark: tools now on only for {names}; every other "
            "fallback model is off.",
            ephemeral=True,
        )
        return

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
        await _say(
            client,
            command,
            f":white_check_mark: *{key}* set to `{inline_code(str(norm))}`. it applies to new turns.",
            ephemeral=True,
        )
        return

    if key in {"recaps", "recap_channel_id"}:
        if norm in {"false", "none"}:
            if runtime.db:
                runtime.db.cancel_reminders_by_kind("recap_public")
                runtime.db.cancel_reminders_by_kind("recap_reminder")
            msg = ":white_check_mark: daily recaps disabled and pending reminders cancelled."
            await _say(client, command, msg, ephemeral=True)
            return
        try:
            from bot.features import scheduler
            scheduler._ensure_recap_jobs()
        except Exception:
            pass
        if key == "recap_channel_id":
            await _say(client, command, f":white_check_mark: daily recap channel set to <#{norm}>.", ephemeral=True)
            return
        await _say(client, command, ":white_check_mark: daily recaps enabled.", ephemeral=True)
        return

    if key == "daily_digest":
        if norm == "false":
            if runtime.db:
                runtime.db.cancel_reminders_by_kind("digest")
            await _say(client, command, ":white_check_mark: daily digest disabled and pending jobs cancelled.", ephemeral=True)
            return
        try:
            from bot.features import scheduler
            scheduler._ensure_digest_job()
        except Exception:
            pass
        await _say(client, command, ":white_check_mark: daily digest enabled.", ephemeral=True)
        return

    if key in _URL_CONFIG_KEYS:
        if norm:
            await _say(client, command, f":white_check_mark: *{key}* set to `{inline_code(str(norm))}`.", ephemeral=True)
        else:
            await _say(client, command, f":white_check_mark: *{key}* cleared; back to the default.", ephemeral=True)
        return

    await _say(client, command, f":white_check_mark: updated *{key}* to `{inline_code(str(norm))}`.", ephemeral=True)


async def cmd_imageaccess(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    if not runtime.settings.is_admin(user):
        await _say(client, command, "only admins can manage image access.", ephemeral=True)
        return
    parts = (command.get("text") or "").split()
    action = parts[0].lower() if parts else "list"
    if action == "list":
        env_users = sorted(runtime.settings.image_user_ids)
        runtime_users = sorted(image_access.extra(runtime.db))
        lines = ["*image generation access*"]
        lines.append(
            "• from `IMAGE_ALLOWED_USER_IDS`: "
            + (", ".join(f"<@{u}>" for u in env_users) if env_users else "_none_")
        )
        lines.append(
            "• added at runtime: "
            + (", ".join(f"<@{u}>" for u in runtime_users) if runtime_users else "_none_")
        )
        lines.append("• admins always have access.")
        lines.append("_use `/nugget imageaccess add @user` or `remove @user`_")
        await _say(client, command, "\n".join(lines), ephemeral=True)
        return

    if action not in {"add", "remove"} or len(parts) < 2:
        await _say(client, command, "usage: `/nugget imageaccess [list|add @user|remove @user]`", ephemeral=True)
        return
    token = extract_id(parts[1], "U")
    if not token:
        await _say(client, command, "pass a Slack @mention or user id.", ephemeral=True)
        return
    if action == "add":
        image_access.add(runtime.db, token)
        await _say(client, command, f":white_check_mark: <@{token}> can generate images now.", ephemeral=True)
        return
    image_access.remove(runtime.db, token)
    await _say(client, command, f":white_check_mark: removed image access for <@{token}>.", ephemeral=True)


async def cmd_sysinfo(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    if not runtime.settings.is_admin(user):
        await _say(client, command, "only admins can inspect system diagnostics.", ephemeral=True)
        return
    info = collect_system_diagnostics(runtime.settings, runtime.db, runtime.started_at)
    await _say(client, command, format_system_diagnostics(info), ephemeral=True)


async def cmd_todo(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    text = (command.get("text") or "").strip()
    parts = text.split(maxsplit=1)
    sub = parts[0].lower() if parts else "list"
    arg = parts[1].strip() if len(parts) > 1 else ""

    if sub in {"list", "show", "all", "ls"}:
        show_all = sub == "all" or arg == "all"
        tasks = runtime.db.list_tasks(user, show_all=show_all) if runtime.db else []
        if not tasks:
            msg = (
                "you don't have any pending tasks! :tada:"
                if not show_all
                else "you don't have any tasks recorded yet."
            )
            await _say(client, command, msg, ephemeral=True)
            return
        lines = [f"*your tasks ({'all' if show_all else 'pending'}):*"]
        for t in tasks:
            box = ":white_check_mark:" if t["done"] else ":white_square:"
            title = escape_mrkdwn(str(t["title"]))
            title = f"~{title}~" if t["done"] else title
            lines.append(f"{box} `#{t['id']}` {title}")
        lines.append("\n_use `/nugget todo add <text>`, `/nugget todo done <id>`, `/nugget todo rm <id>`_")
        await _say(client, command, "\n".join(lines), ephemeral=True)
        return

    if sub in {"add", "new", "+", "create"}:
        if not arg:
            await _say(client, command, "usage: `/nugget todo add <task description>`", ephemeral=True)
            return
        task_id = runtime.db.add_task(user, arg) if runtime.db else 0
        if not task_id:
            await _say(
                client,
                command,
                "you have 200 pending tasks already. finish or remove some first (`/nugget todo clear`).",
                ephemeral=True,
            )
            return
        await _say(client, command, f":white_check_mark: added task `#{task_id}`: {inline_code(arg)}", ephemeral=True)
        return

    if sub in {"done", "complete", "check", "finish", "x"}:
        try:
            task_id = int(arg.lstrip("#"))
        except ValueError:
            await _say(client, command, "usage: `/nugget todo done <id>`", ephemeral=True)
            return
        ok = runtime.db.complete_task(task_id, user) if runtime.db else False
        if ok:
            await _say(client, command, f":white_check_mark: completed task `#{task_id}`! :tada:", ephemeral=True)
        else:
            await _say(client, command, f"task `#{task_id}` not found in your list.", ephemeral=True)
        return

    if sub in {"undone", "reopen", "uncheck"}:
        try:
            task_id = int(arg.lstrip("#"))
        except ValueError:
            await _say(client, command, "usage: `/nugget todo undone <id>`", ephemeral=True)
            return
        ok = runtime.db.uncomplete_task(task_id, user) if runtime.db else False
        if ok:
            await _say(client, command, f":white_square: reopened task `#{task_id}`.", ephemeral=True)
        else:
            await _say(client, command, f"task `#{task_id}` not found in your list.", ephemeral=True)
        return

    if sub in {"rm", "delete", "del", "remove"}:
        try:
            task_id = int(arg.lstrip("#"))
        except ValueError:
            await _say(client, command, "usage: `/nugget todo rm <id>`", ephemeral=True)
            return
        ok = runtime.db.delete_task(task_id, user) if runtime.db else False
        if ok:
            await _say(client, command, f":wastebasket: deleted task `#{task_id}`.", ephemeral=True)
        else:
            await _say(client, command, f"task `#{task_id}` not found in your list.", ephemeral=True)
        return

    if sub in {"clear", "cleanup", "prune"}:
        count = runtime.db.clear_completed_tasks(user) if runtime.db else 0
        await _say(client, command, f":wastebasket: cleared {count} completed task(s).", ephemeral=True)
        return

    # Treat bare `/nugget todo buy milk` as adding a task directly
    task_id = runtime.db.add_task(user, text) if runtime.db else 0
    await _say(client, command, f":white_check_mark: added task `#{task_id}`: {inline_code(text)}", ephemeral=True)


# ------------------------------------------------------------------- helpers
async def cmd_memory(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    if not (
        user == runtime.settings.owner_user_id or runtime.settings.is_admin(user)
    ):
        await _say(client, command, "semantic memory is admin only.", ephemeral=True)
        return
    if runtime.agent is None or runtime.db is None:
        await _say(client, command, "semantic memory is not available.", ephemeral=True)
        return
    text = (command.get("text") or "").strip()
    parts = text.split(maxsplit=1)
    sub = parts[0].lower() if parts else "status"
    arg = parts[1].strip() if len(parts) > 1 else ""
    if sub in {"search", "find", "backfill"} and not _private_access(user):
        await _say(
            client,
            command,
            "searching or backfilling memory can read the owner's private chats; "
            "only the owner can do that.",
            ephemeral=True,
        )
        return
    index = runtime.agent.memory

    if sub in {"status", "info", ""}:
        count = runtime.db.count_memory_vectors(index.model) if index.model else 0
        state = "on" if index.enabled else "off"
        await _say(
            client,
            command,
            f"semantic memory: *{state}* · model `{inline_code(str(index.model or 'none'))}` · `{count}` turns indexed",
            ephemeral=True,
        )
        return

    if sub == "backfill":
        if not index.enabled:
            await _say(client, command, "set `AI_EMBEDDING_MODEL` first.", ephemeral=True)
            return
        try:
            limit = max(1, min(5000, int(arg or 500)))
        except ValueError:
            limit = 500
        await _say(
            client,
            command,
            f"indexing up to {limit} old turns. i'll DM you when it's done.",
            ephemeral=True,
        )
        backfill_task = asyncio.create_task(_backfill_memory(limit, user))
        _background_tasks.add(backfill_task)
        backfill_task.add_done_callback(_background_tasks.discard)
        return

    if sub in {"search", "find"}:
        if not arg:
            await _say(client, command, "usage: `/nugget memory search <query>`", ephemeral=True)
            return
        results = await index.search(runtime.db, arg, 8)
        if not results:
            await _say(client, command, "nothing matching that in semantic memory.", ephemeral=True)
            return
        lines = [f"*memory matches for* `{inline_code(arg)}`"]
        for item in results:
            lines.append(
                f"- `{float(item.get('score') or 0):.2f}` {inline_code(str(item.get('conversation') or '')[:40])}: "
                f"{inline_code(str(item.get('text') or '')[:180])}"
            )
        await _say(client, command, "\n".join(lines), ephemeral=True)
        return

    await _say(
        client,
        command,
        "usage: `/nugget memory [status|search <query>|backfill [n]]`",
        ephemeral=True,
    )


async def _backfill_memory(limit: int, user: str) -> None:
    try:
        if runtime.agent is None or runtime.db is None:
            return
        indexed = await runtime.agent.memory.backfill(runtime.db, limit)
        await post(
            runtime.client,
            user,
            f"semantic memory backfill done: indexed {indexed} turn(s).",
        )
    except Exception:
        logger.exception("memory backfill failed")


async def cmd_storage(ack, command, client) -> None:
    await ack()
    user = command.get("user_id")
    if not runtime.settings.is_admin(user):
        await _say(client, command, "storage is admin only.", ephemeral=True)
        return
    if runtime.db is None:
        await _say(client, command, "database is not available.", ephemeral=True)
        return
    report = await asyncio.to_thread(retention.storage_report, runtime.settings, runtime.db)
    if (command.get("text") or "").strip().lower() == "prune":
        result = await asyncio.to_thread(retention.prune_now, runtime.db, runtime.settings)
        report += (
            f"\n• pruned: {result['messages']} messages, {result['vectors']} vectors, "
            f"{result['sandboxes']} sandboxes, {result['backups']} backups, "
            f"{result['dm_chats']} dm chats, {result['secret_markers']} secret markers"
            f"\n• workflow rows: {result['reminders']} reminders, "
            f"{result['scheduled_tasks']} scheduled tasks, "
            f"{result['pending_actions']} approvals, "
            f"{result['anchor_proposals']} anchor proposals, "
            f"{result['expired_bans']} expired bans, "
            f"{result['kv_keys']} old kv keys"
            f"\n• misc rows: {result['feedback']} feedback, {result['notes']} notes, "
            f"{result['member_events']} member events, {result['message_counts']} message counts, "
            f"{result['bot_threads']} bot threads, {result['closed_polls']} closed polls, "
            f"{result['emoji_uploads']} emoji uploads, {result['usage_rows']} usage rows, "
            f"{result['access_requests']} access requests, {result['ping_police']} ping rows"
        )
    else:
        report += "\n_`/nugget storage prune` to clear old history and stale sandboxes now_"
    await _say(client, command, report, ephemeral=True)


async def _say(client, command: dict[str, Any], text: str, *, ephemeral: bool = True) -> None:
    # post/post_ephemeral split oversized text into labeled Slack-sized
    # chunks centrally, so long output (help, config list, ...) needs no
    # special handling here.
    if ephemeral:
        await post_ephemeral(client, command["channel_id"], command["user_id"], text)
    else:
        await post(client, command["channel_id"], text)



