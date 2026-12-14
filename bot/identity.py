"""Identity names and the Boi Slack profile.

The bot app and Boi are two Slack identities in one process. When both carry the
same display name, every message looks like it came from one confusing bot. This
module keeps one canonical name for Boi, repairs an account that still carries
the bot app's name, and lets the owner rename it from chat.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from slack_sdk.web.async_client import AsyncWebClient

from bot.config import Settings
from bot.db import Database
from bot.utils.text import redact_error

DEFAULT_BOI_NAME = "Chicen Nugget Boi"
BOI_NAME_KEY = "config:boi_name"


def assistant_name(settings: Settings | object, db: Database | None = None) -> str:
    """The configured display name for Boi, never empty.

    ``/nugget boi name`` stores a SQLite override so the prompt, App Home and
    account screen agree with the live Slack profile. The env value stays the
    default for a fresh database.
    """
    values = []
    if db is not None:
        values.append(db.kv_get(BOI_NAME_KEY))
    values.append(getattr(settings, "boi_name", ""))
    bot_name = getattr(settings, "bot_name", "")
    for value in values:
        if isinstance(value, str) and value.strip():
            name = " ".join(value.split())
            if name.lower() in {"off", "none", "0", "false", "no"}:
                continue
            if _same_identity(name, bot_name):
                return DEFAULT_BOI_NAME
            return name
    return DEFAULT_BOI_NAME


def _key(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _same_identity(left: str | None, right: str | None) -> bool:
    """Compare names while tolerating punctuation and a trailing "bot"."""
    a, b = _key(left), _key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return a.removesuffix("bot") == b.removesuffix("bot")


def _profile_names(user: dict | None) -> tuple[str, str]:
    profile = (user or {}).get("profile") or {}
    display = str(profile.get("display_name") or "").strip()
    real = str(
        profile.get("real_name")
        or (user or {}).get("real_name")
        or (user or {}).get("name")
        or ""
    ).strip()
    return display, real


@dataclass
class ProfileNameResult:
    changed: bool = False
    skipped: bool = False
    error: str = ""
    display_name: str = ""
    real_name: str = ""
    desired: str = ""


async def read_profile_names(
    client: AsyncWebClient | None, user_id: str
) -> tuple[str, str]:
    """Return (display_name, real_name) for a user, or ("", "") on failure."""
    if client is None or not user_id:
        return "", ""
    try:
        response = await client.users_info(user=user_id)
        return _profile_names(response.get("user"))
    except Exception:  # noqa: BLE001 - caller reports a friendly error
        return "", ""


async def sync_profile_name(
    client: AsyncWebClient | None,
    user_id: str,
    *,
    desired: str,
    bot_name: str,
    db: Database | None = None,
    force: bool = False,
) -> ProfileNameResult:
    """Rename Boi's own Slack profile, but only when it collides with the app.

    ``force`` is used by the explicit ``/nugget boi name`` command. Startup uses
    the default: repair an account that still carries the bot app's name, and
    leave any custom name the owner chose alone.
    """
    desired = " ".join((desired or "").split())[:80]
    if not desired:
        return ProfileNameResult(error="a name is required", desired=desired)
    if _same_identity(desired, bot_name):
        return ProfileNameResult(
            error="Boi's name must be different from the bot app's name",
            desired=desired,
        )
    if client is None or not user_id:
        return ProfileNameResult(
            error="Boi is not configured (SLACK_USER_TOKEN is missing)",
            desired=desired,
        )

    try:
        response = await client.users_info(user=user_id)
    except Exception as exc:  # noqa: BLE001
        return ProfileNameResult(error=f"could not read the Boi profile: {redact_error(str(exc), 160)}")

    display, real = _profile_names(response.get("user"))
    result = ProfileNameResult(
        display_name=display, real_name=real, desired=desired
    )

    if _same_identity(display or real, desired):
        result.skipped = True
        return result
    if not force and not (
        _same_identity(display, bot_name) or _same_identity(real, bot_name)
    ):
        result.skipped = True
        return result

    profile = {"display_name": desired, "real_name": desired}
    try:
        await client.users_profile_set(profile=profile)
    except Exception as first_exc:  # noqa: BLE001
        # Some workspaces allow a display name but manage the legal/real name.
        # Keep the visible identity distinct even when real_name is locked.
        try:
            await client.users_profile_set(profile={"display_name": desired})
        except Exception:  # noqa: BLE001 - report the original failure
            return ProfileNameResult(
                error=f"Slack rejected the rename: {first_exc}",
                display_name=display,
                real_name=real,
                desired=desired,
            )

    result.changed = True
    result.display_name = desired
    result.real_name = desired
    if db is not None:
        db.kv_set(BOI_NAME_KEY, desired)
    return result
