"""Runtime integration config and setup status.

Values are resolved from SQLite first, then from the environment. That lets the
owner connect Google, the Mac bridge, GitHub, IMAP email, and owner posting from
Slack without editing `.env` on the server.
"""

from __future__ import annotations

import sys
from typing import Any

from bot.api_keys import API_SERVICES, api_key_status
from bot.config import Settings
from bot.db import Database
from bot.identity import assistant_name
from bot.utils.text import escape_mrkdwn, inline_code

SETUP_INTEGRATIONS: tuple[tuple[str, str], ...] = (
    ("google", "Google"),
    ("mac", "Mac"),
    ("github", "GitHub"),
    ("email", "Email"),
    ("apis", "API keys"),
    ("slack", "Slack profile"),
)

# Runtime settings areas in the setup panel. These open modals that write
# SQLite overrides instead of storing credentials.
SETUP_CONFIG_AREAS: tuple[tuple[str, str], ...] = (
    ("ai", "AI & behavior"),
    ("voice", "Voice"),
    ("images", "Images"),
    ("welcome", "Welcome & ping group"),
    ("fallback", "Fallback AI"),
    ("watchers", "Watchers"),
    ("storage", "Storage"),
    ("channels", "Auto-join"),
)

SETUP_AREAS: frozenset[str] = frozenset(
    [name for name, _ in SETUP_INTEGRATIONS] + [name for name, _ in SETUP_CONFIG_AREAS]
)

# Values that must not be typed into chat, even by an admin. They belong in the
# setup modals, which are ephemeral Slack forms.
SECRET_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "google_access_token",
        "google_refresh_token",
        "google_client_secret",
        "google_api_key",
        "mac_bridge_token",
        "github_token",
        "imap_password",
        "slack_owner_token",
        "slack_owner_cookie",
        "ai_router_api_key",
    }
    | {f"api_token:{name}" for name in API_SERVICES}
)

SECRET_SETUP_TARGET: dict[str, str] = {
    "google_access_token": "google",
    "google_refresh_token": "google",
    "google_client_secret": "google",
    "google_api_key": "apis",
    "mac_bridge_token": "mac",
    "github_token": "github",
    "imap_password": "email",
    "slack_owner_token": "slack",
    "slack_owner_cookie": "slack",
    "ai_router_api_key": "fallback",
    **{f"api_token:{name}": "apis" for name in API_SERVICES},
}


def secret_setup_target(key: str) -> str:
    return SECRET_SETUP_TARGET.get(key, "the relevant integration")


def mask_secret(value: str | None) -> str:
    """A placeholder for a stored credential that reveals no characters.

    Chat history is durable and searchable, so even a token's first and last
    four characters should never be posted to Slack. Presence and length are
    enough for the owner to tell that something is saved.
    """
    if not value:
        return "`********` (not set)"
    return f"`********` (set, {len(value)} chars)"

# Keys cleared by `/nugget setup disconnect <integration>`.
DISCONNECT_KEYS: dict[str, tuple[str, ...]] = {
    "google": (
        "google_client_id",
        "google_client_secret",
        "google_refresh_token",
        "google_access_token",
        "google_redirect_uri",
        "google_oauth_state",
        "google_email",
    ),
    "mac": ("mac_bridge_url", "mac_bridge_token"),
    "github": ("github_username", "github_token", "repo_url"),
    "email": ("imap_host", "imap_port", "imap_user", "imap_password"),
    "slack": ("slack_owner_token", "slack_owner_cookie"),
}


def _get(db: Database | None, key: str) -> str:
    value = db.kv_get(f"config:{key}") if db else None
    return value.strip() if isinstance(value, str) else ""


def _active_watchers(db: Database | None, settings: Settings) -> list[str]:
    bits: list[str] = []
    for key, label, default in (
        ("watch_github_ci", "github ci", bool(getattr(settings, "github_watch", False))),
        (
            "watch_github_notifications",
            "github notifications",
            bool(getattr(settings, "watch_github_notifications", False)),
        ),
        ("watch_email", "email", bool(getattr(settings, "watch_email", False))),
    ):
        raw = db.kv_get(f"config:{key}") if db else None
        enabled = (
            default
            if raw is None
            else str(raw).lower() in {"1", "true", "yes", "on"}
        )
        if enabled:
            bits.append(label)
    urls_raw = db.kv_get("config:watch_urls") if db else None
    urls = (
        [item.strip() for item in urls_raw.split(",") if item.strip()]
        if isinstance(urls_raw, str)
        else list(getattr(settings, "watch_urls", ()))
    )
    if urls:
        bits.append(f"urls ({len(urls)})")
    return bits


def _setting(settings: Settings, name: str) -> str:
    value = getattr(settings, name, None)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def google_credentials(db: Database | None, settings: Settings) -> dict[str, str]:
    return {
        "client_id": _get(db, "google_client_id") or _setting(settings, "google_client_id"),
        "client_secret": _get(db, "google_client_secret")
        or _setting(settings, "google_client_secret"),
        "refresh_token": _get(db, "google_refresh_token")
        or _setting(settings, "google_refresh_token"),
        "access_token": _get(db, "google_access_token")
        or _setting(settings, "google_access_token"),
    }


def google_redirect_uri(db: Database | None, settings: Settings) -> str:
    return (
        _get(db, "google_redirect_uri")
        or _setting(settings, "google_redirect_uri")
        or "http://localhost:9876/oauth2callback"
    )


def google_email(db: Database | None) -> str:
    return _get(db, "google_email")


def google_api_key(db: Database | None, settings: Settings) -> str:
    return _get(db, "google_api_key") or _setting(settings, "google_api_key")


def mac_config(db: Database | None, settings: Settings) -> dict[str, str]:
    return {
        "url": _get(db, "mac_bridge_url") or _setting(settings, "mac_bridge_url"),
        "token": _get(db, "mac_bridge_token") or _setting(settings, "mac_bridge_token"),
    }


def github_config(db: Database | None, settings: Settings) -> dict[str, str]:
    return {
        "username": _get(db, "github_username") or _setting(settings, "github_username"),
        "token": _get(db, "github_token") or _setting(settings, "github_token"),
        "repo": _get(db, "repo_url") or _setting(settings, "repo_url"),
    }


def imap_config(db: Database | None, settings: Settings) -> dict[str, str]:
    port = _get(db, "imap_port") or _setting(settings, "imap_port")
    return {
        "host": _get(db, "imap_host") or _setting(settings, "imap_host"),
        "port": port or "993",
        "user": _get(db, "imap_user") or _setting(settings, "imap_user"),
        "password": _get(db, "imap_password") or _setting(settings, "imap_password"),
    }


def owner_token_config(db: Database | None, settings: Settings) -> dict[str, str]:
    return {
        "token": _get(db, "slack_owner_token") or _setting(settings, "slack_owner_token"),
        "cookie": _get(db, "slack_owner_cookie") or _setting(settings, "slack_owner_cookie"),
    }


def clear_integration(db: Database | None, integration: str) -> int:
    """Remove stored settings for one integration. Returns the number cleared."""
    if not db:
        return 0
    removed = 0
    for key in DISCONNECT_KEYS.get(integration, ()):
        if db.kv_get(f"config:{key}") is not None:
            db.kv_del(f"config:{key}")
            removed += 1
    if integration == "google":
        for key in ("cache:google_access_token", "cache:google_token_exp"):
            if db.kv_get(key) is not None:
                db.kv_del(key)
                removed += 1
    return removed


def setup_status_text(
    db: Database | None,
    settings: Settings,
    *,
    owner_posting: bool = False,
    assistant_identity: bool = False,
) -> str:
    """Short status report shared by the setup command and the AI tool."""
    google = google_credentials(db, settings)
    mac = mac_config(db, settings)
    github = github_config(db, settings)
    imap = imap_config(db, settings)
    owner = owner_token_config(db, settings)

    if google["refresh_token"] and google["client_id"] and google["client_secret"]:
        email = escape_mrkdwn(google_email(db) or "")
        google_state = f"connected{f' as {email}' if email else ''}"
    elif google["access_token"]:
        google_state = "access token configured (expires; reconnect for auto-refresh)"
    elif google["client_id"] and google["client_secret"]:
        google_state = "client configured, needs authorization"
    else:
        google_state = "not configured"

    github_user = escape_mrkdwn(github["username"] or "")
    if github["token"] and github_user:
        github_state = f"connected as @{github_user} with a token"
    elif github_user:
        github_state = f"public API only as @{github_user} (no token)"
    elif github["token"]:
        github_state = "token configured, username not set"
    else:
        github_state = "not configured"

    keys = api_key_status(db, settings)
    connected_apis = [
        str(API_SERVICES[name]["label"])
        for name, present in keys.items()
        if present
    ]
    api_state = ", ".join(connected_apis) if connected_apis else "none"

    if imap["host"] and imap["user"] and imap["password"]:
        email_state = (
            f"configured for {escape_mrkdwn(imap['user'])} at {escape_mrkdwn(imap['host'])}"
        )
    else:
        email_state = "not configured"

    if mac["url"]:
        mac_state = f"bridge configured at {escape_mrkdwn(mac['url'])}"
    elif sys.platform == "darwin":
        mac_state = "local macOS control available"
    else:
        mac_state = "not configured (run the companion bridge or deploy on a Mac)"

    if owner_posting:
        slack_state = "native posting active (your own token, no app badge)"
    elif owner["token"]:
        slack_state = (
            "token stored but not validated (run `/nugget setup slack`); posting in your "
            "name currently uses your display name + avatar on a bot message"
        )
    else:
        slack_state = (
            "posting in your name uses your display name + avatar on a bot message. if "
            "Slack shows the bot's own name instead, reinstall the app with "
            "`chat:write.customize` (no personal token needed)"
        )

    boi_state = (
        f"connected as {escape_mrkdwn(assistant_name(settings, db))}"
        if assistant_identity
        else "not configured (SLACK_USER_TOKEN in the server env)"
    )
    watch_bits = _active_watchers(db, settings)
    watch_state = ", ".join(watch_bits) if watch_bits else "none"

    lines = [
        "*integration status*",
        f"• *Google Workspace*: {google_state}",
        f"• *Mac companion*: {mac_state}",
        f"• *GitHub*: {github_state}",
        f"• *API keys*: {api_state}",
        f"• *Email (IMAP)*: {email_state}",
        f"• *Boi user account*: {boi_state}",
        f"• *Your Slack profile*: {slack_state}",
        f"• *Watchers*: {watch_state}",
        "",
        "connect or change these with `/nugget setup`, or ask me to open the setup panel.",
    ]
    return "\n".join(lines)


def prompt_integration_lines(
    db: Database | None,
    settings: Settings,
    *,
    owner_posting: bool = False,
    assistant_identity: bool = False,
    bot_model: str,
    assistant_model: str,
    private: bool = True,
) -> str:
    """Accurate, compact integration status for the persona prompt.

    ``private`` is a DM with the owner (or an owner-equivalent admin). Any other
    turn only learns whether a service is connected: account names and setup
    steps would otherwise sit in the context of a stranger's conversation.
    """
    google = google_credentials(db, settings)
    mac = mac_config(db, settings)
    github = github_config(db, settings)
    imap = imap_config(db, settings)
    owner = owner_token_config(db, settings)

    if google["refresh_token"] and google["client_id"] and google["client_secret"]:
        google_state = "connected"
    elif google["access_token"]:
        google_state = "connected with a temporary access token (reconnect for auto-refresh)"
    elif google["client_id"] and google["client_secret"]:
        google_state = "client configured, needs authorization (use `/nugget setup google`)"
    else:
        google_state = "not configured (use `/nugget setup google`)"
    if mac["url"]:
        mac_state = "connected via companion bridge"
    elif sys.platform == "darwin":
        mac_state = "connected (local macOS control)"
    else:
        mac_state = "not configured (run `scripts/mac_companion.py` and `/nugget setup mac`)"
    email_state = (
        f"connected for {imap['user']}"
        if imap["host"] and imap["user"] and imap["password"]
        else "not configured (use `/nugget setup email`)"
    )
    if owner_posting:
        owner_state = "native, your own token (no app badge)"
    elif owner["token"]:
        owner_state = "token stored but not validated (run `/nugget setup slack`)"
    else:
        owner_state = (
            "your display name + avatar on a bot message. if Slack shows the bot's own "
            "name instead, reinstall the app with `chat:write.customize`; no personal "
            "token is needed"
        )
    gh_user = github["username"] or "not set"
    gh_state = (
        f"@{gh_user} with token"
        if github["token"] and github["username"]
        else (
            f"@{gh_user} public API only"
            if github["username"]
            else "not configured (use `/nugget setup github`)"
        )
    )
    keys = api_key_status(db, settings)
    connected_apis = [
        str(API_SERVICES[name]["label"])
        for name, present in keys.items()
        if present
    ]
    api_state = ", ".join(connected_apis) if connected_apis else "none"
    watcher_state = ", ".join(_active_watchers(db, settings)) or "off"
    if not private:
        google_ok = bool(
            (google["refresh_token"] and google["client_id"] and google["client_secret"])
            or google["access_token"]
        )
        email_ok = bool(imap["host"] and imap["user"] and imap["password"])

        def state(ok: bool) -> str:
            return "connected (owner only)" if ok else "not connected"

        return (
            f"- GitHub: {'connected (owner only)' if github['token'] else 'public reads only'}\n"
            f"- Extra APIs: {state(bool(connected_apis))}\n"
            f"- Google Workspace: {state(google_ok)}\n"
            f"- Mac control: {state(bool(mac['url'] or sys.platform == 'darwin'))}\n"
            f"- Email: {state(email_ok)}\n"
            f"- {assistant_name(settings, db)} user account: "
            f"{'connected' if assistant_identity else 'not connected'}\n"
            "- anything marked owner only is used in the owner's DMs, never in a shared room"
        )
    return (
        f"- GitHub & Hackatime: {gh_state}\n"
        f"- Extra APIs (generic api_request): {api_state}\n"
        f"- Watchers: {watcher_state}\n"
        f"- Google Workspace (Calendar, Gmail, Drive, Docs, Sheets, Slides, Tasks, Contacts, Search Console, Analytics): {google_state}\n"
        f"- Mac companion link (volume, apps, clipboard, lock/sleep, shell): {mac_state}\n"
        f"- Email (IMAP): {email_state}\n"
        f"- Boi personal user account ({assistant_name(settings, db)} / SLACK_USER_TOKEN): "
        f"{'connected' if assistant_identity else 'not configured (server env only)'}\n"
        f"- Posting in the owner's name: {owner_state}\n"
        f"- models: bot app `{inline_code(str(bot_model))}`, Boi `{inline_code(str(assistant_model))}`"
    )


def setup_panel_blocks(requested: str | None = None) -> list[dict[str, Any]]:
    """A DM panel of setup buttons. Secrets are collected in modals, not chat."""
    labels = {
        "google": ("Google", "Calendar, Gmail, Drive, Docs, Sheets, Slides, Tasks, Contacts, SEO"),
        "mac": ("Mac", "Companion bridge or local macOS"),
        "github": ("GitHub", "Username, token and default repo"),
        "email": ("Email", "IMAP inbox and app password"),
        "apis": ("API keys", "Vercel, Cloudflare, Notion, Linear, Sentry"),
        "slack": ("Slack profile", "Post in your own name"),
        "ai": ("AI & behavior", "Models, recaps, ambient replies"),
        "voice": ("Voice", "Qwen3 TTS voice, language and style"),
        "images": ("Images", "Nano Banana model, fallback and cost"),
        "welcome": ("Welcome", "Messages, watched channels and ping group"),
        "fallback": ("Fallback AI", "OpenAI-compatible endpoint for when HCAI is unavailable"),
        "watchers": ("Watchers", "CI, notifications, email, URLs"),
        "storage": ("Storage", "Retention and cleanup"),
        "channels": ("Auto-join", "Channels to join on boot"),
    }
    if requested and requested in labels:
        title, detail = labels[requested]
        intro = f"*{title} setup* - {detail}. tap the button to open the form."
        keys = (requested,)
    else:
        intro = "pick a setup area. secrets open in a Slack form, never in chat."
        keys = tuple(labels)
    buttons = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": labels[key][0]},
            "action_id": f"setup_open_{key}",
            "value": key,
        }
        for key in keys
    ]
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": intro}}
    ]
    for index in range(0, len(buttons), 4):
        blocks.append({"type": "actions", "elements": buttons[index : index + 4]})
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "`/nugget setup status` shows what is connected. "
                    "`/nugget setup disconnect <name>` removes stored credentials.",
                }
            ],
        }
    )
    return blocks
