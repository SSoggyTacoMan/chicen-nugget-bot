from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Mapping
from contextlib import suppress

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.web.async_client import AsyncWebClient

from bot import ambient, integrations
from bot.ai import images as image_settings
from bot.ai import quota_watch
from bot.ai.agent import Agent
from bot.ai.budget import Budget
from bot.ai.gate import Gate
from bot.ai.limits import RateLimiter
from bot.ai.providers import fallback_provider
from bot.config import secure_runtime_paths, settings
from bot.db import Database
from bot.features import access, scheduler
from bot.features import control as control_channel
from bot.handlers import register
from bot.identity import BOI_NAME_KEY, assistant_name, sync_profile_name
from bot.logging_setup import setup_logging
from bot.owner_posting import activate_owner_posting
from bot.runtime import runtime
from bot.slack_api import (
    app_manage_url,
    clear_display_cache,
    ensure_public_member,
    post,
)

logger = logging.getLogger(__name__)


async def run() -> None:
    # New files (db, WAL, logs, sandboxes) should never be group/world readable.
    with suppress(OSError):
        os.umask(0o077)
    setup_logging()
    problems = settings.missing_required()
    if problems:
        raise SystemExit(
            "cannot start:\n  - " + "\n  - ".join(problems) + "\n\ncopy .env.example to .env and fill it in."
        )

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    db.init()
    secure_runtime_paths(settings)
    runtime.db = db
    runtime.settings = settings
    runtime.started_at = time.time()

    app = AsyncApp(token=settings.slack_bot_token)
    runtime.app = app
    runtime.client = app.client

    try:
        auth = await app.client.auth_test()
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"slack auth failed: {exc}\ncheck SLACK_BOT_TOKEN.") from exc

    runtime.bot_user_id = auth.get("user_id") or ""
    runtime.bot_id = auth.get("bot_id") or ""
    runtime.team_id = auth.get("team_id") or ""

    auto_join = settings.auto_join_channels
    stored_join = db.kv_get("config:auto_join_channels")
    if stored_join is not None:
        auto_join = tuple(
            item.strip() for item in stored_join.split(",") if item.strip()
        )
    for channel_id in auto_join:
        if channel_id == "*" or channel_id[:1] not in {"C", "G"}:
            logger.warning(
                "auto-join expects channel ids, not %r; skipping", channel_id
            )
            continue
        try:
            status = await ensure_public_member(app.client, channel_id)
            logger.info("auto-join %s: %s", channel_id, status)
        except Exception:
            logger.warning("auto-join failed for %s", channel_id, exc_info=True)

    scope_headers = getattr(auth, "headers", None)
    scopes = (
        scope_headers.get("x-oauth-scopes", "")
        if isinstance(scope_headers, Mapping)
        else ""
    )
    if isinstance(scopes, str) and scopes and "chat:write.customize" not in scopes:
        logger.warning(
            "chat:write.customize is not granted; as_user posting will fail until the "
            "app is reinstalled"
        )
        app_id = auth.get("bot_id") or ""
        warned = db.kv_get("warned:customize_scope")
        if settings.owner_user_id and warned != app_id:
            url = await app_manage_url(app.client)
            sent = await post(
                app.client,
                settings.owner_user_id,
                "posting in your name needs one reinstall, not a personal token. "
                f"the app has `chat:write.customize` in its manifest but Slack hasn't "
                f"applied it yet: <{url}|reinstall the app>. after that, "
                "`as_user=true` works.",
            )
            if sent:
                db.kv_set("warned:customize_scope", app_id)

    user_client = None
    api_token = settings.slack_user_token or settings.slack_web_token
    api_cookie = ""
    if api_token and api_token.startswith("xoxc"):
        api_cookie = settings.slack_user_cookie or settings.slack_web_cookie or ""
    if api_token:
        headers = {"Cookie": f"d={api_cookie}"} if api_cookie else {}
        user_client = AsyncWebClient(token=api_token, headers=headers)
        try:
            user_auth = await user_client.auth_test()
            runtime.user_id = user_auth.get("user_id") or ""
            logger.info(
                "user api token active as %s (%s)", user_auth.get("user"), runtime.user_id
            )
            web_token = settings.slack_web_token or settings.slack_user_token
            web_cookie = settings.slack_web_cookie or settings.slack_user_cookie
            if web_token and web_cookie and web_token.startswith("xoxc"):
                from bot.user_gateway import UserGateway

                runtime.user_gateway = UserGateway(
                    token=web_token,
                    cookie=web_cookie,
                    user_id=runtime.user_id,
                    user_client=user_client,
                )
                logger.info("user gateway using browser session")
        except Exception as exc:  # noqa: BLE001
            logger.warning("user token is set but invalid: %s", exc)
            user_client = None
    runtime.user_client = user_client

    if user_client and runtime.user_id:
        # The user account is often created with the bot app's name, which makes
        # two identities look like one confusing bot. Repair that collision, and
        # enforce a name saved by `/nugget boi name`. A manual Slack rename
        # without a stored name is left alone.
        try:
            stored_name = db.kv_get(BOI_NAME_KEY) if db is not None else None
            force_name = isinstance(stored_name, str) and bool(stored_name.strip())
            name_result = await sync_profile_name(
                user_client,
                runtime.user_id,
                desired=assistant_name(settings, db),
                bot_name=settings.bot_name,
                db=db,
                force=force_name,
            )
            if name_result.changed:
                clear_display_cache()
                logger.info(
                    "renamed the Boi account to %s so it no longer matches the bot app",
                    name_result.desired,
                )
                if settings.owner_user_id:
                    with suppress(Exception):
                        await post(
                            app.client,
                            settings.owner_user_id,
                            f"renamed the Boi Slack account to *{name_result.desired}* "
                            "so it no longer looks like the bot app. `/nugget accounts` "
                            "shows both identities.",
                        )
            elif name_result.error:
                logger.warning("Boi account name check: %s", name_result.error)
        except Exception:  # noqa: BLE001 - a profile rename must not stop startup
            logger.warning("Boi account name check failed", exc_info=True)

    if db is not None:
        # A private channel with the owner and both bots is already a control
        # room; adopt it instead of asking the owner to create another one.
        try:
            adopted = await control_channel.adopt_existing_control_channel(
                app.client, db, settings
            )
            if adopted:
                logger.info("using %s as the control channel", adopted)
                if settings.owner_user_id:
                    with suppress(Exception):
                        await post(
                            app.client,
                            settings.owner_user_id,
                            f"using <#{adopted}> as the private control room. messages there "
                            "answer without a mention and show up as Boi.",
                        )
        except Exception:  # noqa: BLE001 - adoption must not stop startup
            logger.warning("control channel adoption failed", exc_info=True)

    owner_result = await activate_owner_posting(db, settings)
    if owner_result.error:
        if integrations.owner_token_config(db, settings)["token"]:
            logger.warning(
                "owner posting disabled: %s",
                owner_result.error,
            )
    owner_client = owner_result.client

    if settings.ai_enabled:
        runtime.budget = Budget(settings, db)
        runtime.ai_limiter = RateLimiter(settings.ai_rate_limit_per_minute)
        runtime.ai_global_limiter = RateLimiter(settings.ai_global_rate_limit_per_minute)
        try:
            runtime.agent = Agent(
                settings,
                db,
                client=app.client,
                user_client=user_client,
                bot_user_id=runtime.bot_user_id,
                user_id=runtime.user_id,
                budget=runtime.budget,
            )
            logger.info(
                "ai agent enabled with bot model %s%s; Boi model %s%s; quick model %s%s",
                settings.ai_model,
                f" (fallback {settings.ai_fallback_model})" if settings.ai_fallback_model else "",
                settings.ai_assistant_model,
                f" (fallback {settings.ai_assistant_fallback_model})"
                if settings.ai_assistant_fallback_model
                else "",
                settings.ai_assistant_fast_model or "off",
                (
                    f" (fallback {settings.ai_assistant_fast_fallback_model})"
                    if settings.ai_assistant_fast_fallback_model
                    else ""
                ),
            )
            logger.info(
                "code model %s%s; tts %s with voice %s",
                settings.ai_code_model or "same as chat",
                f" (fallback {settings.ai_code_fallback_model})"
                if settings.ai_code_fallback_model
                else "",
                settings.tts_model or "off",
                settings.tts_voice,
            )
            image_cfg = image_settings.imagine_config(settings, runtime.db)
            logger.info(
                "image model %s%s",
                image_cfg.model or "off",
                f" (fallback {image_cfg.fallback})" if image_cfg.fallback else "",
            )
            logger.info(
                "transcription model %s%s",
                settings.transcribe_model or "off",
                f" (fallback {settings.transcribe_fallback_model})"
                if settings.transcribe_fallback_model
                else "",
            )
            router = fallback_provider(settings, db)
            logger.info(
                "fallback ai %s",
                (
                    f"{', '.join(router.models)} at {router.base_url}"
                    if router
                    else "off (not configured)"
                ),
            )
            status = runtime.budget.status()
            global_stop = (
                f"${settings.ai_daily_budget_usd:.2f}/day"
                if settings.ai_daily_budget_usd > 0
                else "off (account limit applies)"
            )
            logger.info(
                "ai usage: $%.4f total, %s calls today; per-user cap %s/day; bot-wide stop %s; "
                "limits %s/min per user, %s/min total",
                status.spent,
                status.calls,
                f"${settings.ai_user_daily_budget_usd:.2f}",
                global_stop,
                settings.ai_rate_limit_per_minute or "off",
                settings.ai_global_rate_limit_per_minute or "off",
            )
            if settings.ai_gate_enabled:
                runtime.gate = Gate(settings, budget=runtime.budget)
                logger.info(
                    "gate enabled with %s at %s; ambient replies %s (cooldown %ss)",
                    settings.ai_gate_model,
                    runtime.gate.jev.url,
                    ambient.describe(settings, db),
                    settings.ai_ambient_cooldown,
                )
        except Exception:  # noqa: BLE001
            logger.exception("failed to initialise the ai agent; continuing without it")
            runtime.agent = None

    if runtime.agent is not None:
        quota_watch.start()

    register(app)

    if settings.access_enabled:
        try:
            ts = await access.ensure_panel(app.client)
            if ts:
                logger.info("access panel ready")
            else:
                logger.warning(
                    "access panel could not be posted; set ACCESS_PANEL_CHANNEL_ID "
                    "and invite me to that channel"
                )
        except Exception:  # noqa: BLE001
            logger.exception("failed to prepare the access panel")

    if settings.recap_channel_id:
        try:
            status = await ensure_public_member(app.client, settings.recap_channel_id)
            if status == "joined":
                logger.info("joined recap channel %s", settings.recap_channel_id)
            elif status == "member":
                logger.info("already in recap channel %s", settings.recap_channel_id)
            elif status == "missing_scope":
                logger.warning(
                    "cannot join recap channel %s: missing channels:join scope "
                    "(reinstall the app from the manifest, or invite me manually)",
                    settings.recap_channel_id,
                )
            elif status == "private":
                logger.warning(
                    "recap channel %s is private or archived; invite me manually",
                    settings.recap_channel_id,
                )
            else:
                logger.warning("could not join recap channel %s", settings.recap_channel_id)
        except Exception:  # noqa: BLE001
            logger.exception("failed to prepare the recap channel")

    scheduler.start()

    logger.info(
        "%s online as bot user %s (%s) | ai=%s welcomer=%s access=%s user_token=%s owner_native=%s",
        settings.bot_name,
        runtime.bot_user_id,
        auth.get("team"),
        settings.ai_enabled,
        settings.welcomer_enabled,
        settings.access_enabled,
        bool(user_client),
        bool(owner_client),
    )
    logger.info("starting socket mode...")

    gateway_task = None
    if runtime.user_gateway:
        gateway_task = asyncio.create_task(runtime.user_gateway.start())

    handler = AsyncSocketModeHandler(app, settings.slack_app_token)
    try:
        await handler.start_async()
    finally:
        if runtime.user_gateway:
            await runtime.user_gateway.stop()
        if gateway_task:
            gateway_task.cancel()
            with suppress(asyncio.CancelledError):
                await gateway_task
        if runtime.agent is not None:
            browser = getattr(runtime.agent.toolbox, "_browser_manager", None)
            if browser is not None:
                with suppress(Exception):
                    await browser.shutdown()
        await quota_watch.stop()
        await scheduler.stop()
        with suppress(Exception):
            db.close()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(run())
