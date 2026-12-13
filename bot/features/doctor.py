"""`/nugget doctor`: one pass over the things that usually break."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
from pathlib import Path

import httpx

from bot import integrations
from bot.features import control as control_channel
from bot.identity import read_profile_names
from bot.runtime import runtime
from bot.slack_api import channel_info, granted_scopes, post_ephemeral
from bot.utils.text import escape_mrkdwn, inline_code

logger = logging.getLogger(__name__)

MANIFEST_PATH = Path(__file__).resolve().parents[2] / "slack-app-manifest.json"


async def cmd_doctor(ack, command, client) -> None:
    await ack()
    channel = command["channel_id"]
    user = command["user_id"]
    if not runtime.settings.is_admin(user):
        await post_ephemeral(client, channel, user, "doctor is admin only.")
        return
    lines = ["*nugget doctor*"]
    ok = ":white_check_mark:"
    warn = ":warning:"

    try:
        lines.append(f"{ok} sqlite: {runtime.db.integrity_check()}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"{warn} sqlite: {escape_mrkdwn(str(exc))}")

    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        expected = set(
            ((manifest.get("oauth_config") or {}).get("scopes") or {}).get("bot")
            or []
        )
        actual = await granted_scopes(runtime.client)
        if actual is None:
            lines.append(f"{warn} bot scopes: could not read them")
        else:
            missing = sorted(expected - actual)
            if missing:
                lines.append(f"{warn} bot scopes missing: `{inline_code(', '.join(missing))}`")
            else:
                lines.append(f"{ok} bot scopes match the manifest")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"{warn} bot scopes: {escape_mrkdwn(str(exc))}")

    if runtime.user_client is None:
        lines.append(f"{warn} boi: not configured")
    else:
        try:
            auth = await runtime.user_client.auth_test()
            user_id = str(auth.get("user_id") or runtime.user_id or "")
            display, real = await read_profile_names(runtime.user_client, user_id)
            name = display or real
            suffix = f" as `{inline_code(name)}`" if name else ""
            lines.append(f"{ok} boi: <@{user_id}>{suffix}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{warn} boi: {escape_mrkdwn(str(exc))}")

    control_id = control_channel.control_channel_id()
    if not control_id:
        lines.append(
            f"{warn} control: not set (a private agentic-helpers room with both bots is adopted on start)"
        )
    else:
        info = await channel_info(runtime.client, control_id)
        name = f"#{info.get('name')}" if info and info.get("name") else control_id
        if info is None:
            state = "unreadable"
        elif info.get("is_archived"):
            state = "archived"
        elif info.get("is_member"):
            state = "joined"
        else:
            state = "not joined"
        lines.append(
            f"{ok if state == 'joined' else warn} control: <#{control_id}> "
            f"({escape_mrkdwn(str(name))}, {state})"
        )

    settings = runtime.settings
    if settings.ai_enabled:
        from bot.ai.providers import describe_provider, main_provider

        style = describe_provider(main_provider(settings, runtime.db))
        lines.append(
            f"{ok} ai: `{inline_code(settings.ai_model)}` -> `{inline_code(settings.ai_base_url)}` ({style})"
        )
    else:
        lines.append(f"{warn} ai: disabled or missing AI_API_KEY")

    try:
        from bot.ai import tts

        voice = tts.voice_config(settings, runtime.db)
        if settings.ai_enabled and voice.model:
            lines.append(
                f"{ok} voice: `{inline_code(voice.model)}` · {inline_code(str(voice.voice))}/{inline_code(str(voice.language))}"
            )
        else:
            lines.append(f"{warn} voice: off")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"{warn} voice: {escape_mrkdwn(str(exc))}")

    try:
        from bot.ai.providers import describe_provider, fallback_provider
        from bot.ai.quota import describe as quota_description

        router = fallback_provider(settings, runtime.db)
        if router:
            models = ", ".join(f"`{inline_code(str(model))}`" for model in router.models)
            style = describe_provider(router.provider)
            tool_models = [
                model for model in router.models if router.supports_tools_for(model)
            ]
            mode = (
                "tools on: " + ", ".join(f"`{inline_code(str(model))}`" for model in tool_models)
                if tool_models
                else "text-only"
            )
            lines.append(
                f"{ok} fallback ai: {models} at `{inline_code(router.base_url)}` ({style}, {mode})"
            )
        else:
            lines.append(f"{warn} fallback ai: not configured")
        hacai_state = quota_description(runtime.db)
        if hacai_state:
            lines.append(f"{warn} {hacai_state}")
        if settings.ai_gate_enabled:
            from bot.ai.providers import jev_fallbacks

            jev_models = [m for _, _, m in jev_fallbacks(settings, runtime.db)]
            if jev_models:
                lines.append(
                    f"{ok} jev fallback: "
                    + ", ".join(f"`{inline_code(str(m))}`" for m in jev_models)
                )
            else:
                lines.append(
                    f"{warn} jev fallback: off (needs the fallback endpoint and key, "
                    "and `ai_jev_fallback_models` not `skip`)"
                )
    except Exception as exc:  # noqa: BLE001
        lines.append(f"{warn} fallback ai: {escape_mrkdwn(str(exc))}")

    memory = runtime.agent.memory if runtime.agent is not None else None
    if memory is None or not memory.enabled:
        lines.append(f"{warn} memory: embeddings off")
    else:
        try:
            vector = await asyncio.wait_for(memory.embed("doctor check"), timeout=8)
            if vector:
                lines.append(f"{ok} memory: `{inline_code(memory.model)}` ({len(vector)}d)")
            else:
                lines.append(f"{warn} memory: embedding endpoint returned nothing")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{warn} memory: {escape_mrkdwn(str(exc))}")

    if importlib.util.find_spec("playwright") is None:
        lines.append(f"{warn} browser: playwright is not installed")
    elif not settings.browser_enabled:
        lines.append(f"{warn} browser: disabled")
    else:
        lines.append(f"{ok} browser: playwright present")

    sandbox = Path(getattr(settings, "sandbox_dir", settings.data_dir / "sandboxes"))
    lines.append(
        f"{ok if sandbox.exists() else warn} sandbox: host path `{inline_code(str(sandbox))}`"
    )
    try:
        from bot.features import retention

        report = await asyncio.to_thread(retention.storage_report, settings, runtime.db)
        lines.append(f"{ok} storage: {report.splitlines()[1]}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"{warn} storage: {escape_mrkdwn(str(exc))}")

    github = integrations.github_config(runtime.db, settings)
    token = (github.get("token") or "").strip()
    if not token:
        lines.append(f"{warn} github: no token, reads only")
    else:
        repo = (github.get("repo") or "").strip()
        repo = repo.replace("https://github.com/", "").removesuffix(".git")
        try:
            async with httpx.AsyncClient(timeout=12) as http:
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "chicen-nugget-bot",
                }
                user_resp = await http.get("https://api.github.com/user", headers=headers)
                if user_resp.status_code != 200:
                    lines.append(
                        f"{warn} github: token rejected ({user_resp.status_code})"
                    )
                else:
                    login = (user_resp.json() or {}).get("login")
                    if "/" in repo:
                        repo_resp = await http.get(
                            f"https://api.github.com/repos/{repo}", headers=headers
                        )
                        permissions = (
                            (repo_resp.json() or {}).get("permissions")
                            if repo_resp.status_code == 200
                            else {}
                        )
                        push = "write" if permissions.get("push") else "read"
                        lines.append(
                            f"{ok} github: @{escape_mrkdwn(str(login))}, "
                            f"{escape_mrkdwn(str(repo))} ({push})"
                        )
                    else:
                        lines.append(f"{ok} github: @{escape_mrkdwn(str(login))}, no repo set")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{warn} github: {escape_mrkdwn(str(exc))}")

    lines.append(f"{ok} gateway: {'on' if runtime.user_gateway else 'off'}")
    try:
        from bot.features import watchers

        w = watchers.watcher_config()
        active_watchers = []
        if w["github_ci"]:
            active_watchers.append("github ci")
        if w["github_notifications"]:
            active_watchers.append("github notifications")
        if w["email"]:
            active_watchers.append("email")
        if w["urls"]:
            active_watchers.append(f"urls ({len(w['urls'])})")
    except Exception:  # noqa: BLE001
        active_watchers = []
    lines.append(
        f"{ok if active_watchers else warn} watchers: "
        f"{', '.join(active_watchers) if active_watchers else 'off'}"
    )
    await post_ephemeral(client, channel, user, "\n".join(lines))
