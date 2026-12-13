"""Storage retention: old history, stale sandboxes, old backups."""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from datetime import datetime
from pathlib import Path

from bot.ai.sandbox import SandboxManager
from bot.config import Settings
from bot.db import Database
from bot.utils.tz import tzinfo

logger = logging.getLogger(__name__)

_last_day = ""


def _human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            try:
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _manager(settings: Settings) -> SandboxManager:
    return SandboxManager(
        settings.sandbox_dir,
        max_workspaces=settings.sandbox_max_workspaces,
        exec_timeout=settings.sandbox_exec_timeout,
        max_exec_timeout=settings.sandbox_max_exec_timeout,
    )


def _cfg_int(db: Database | None, key: str, default: int) -> int:
    raw = db.kv_get(f"config:{key}") if db else None
    try:
        return int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _cfg_float(db: Database | None, key: str, default: float) -> float:
    raw = db.kv_get(f"config:{key}") if db else None
    try:
        value = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default
    # non-finite values would make the low-disk comparison meaningless
    if value != value or value in (float("inf"), float("-inf")):  # noqa: PLR0124 - intentional NaN check
        return default
    return max(0.0, value)


def prune_now(db: Database, settings: Settings) -> dict[str, object]:
    # clamp: a huge value would overflow datetime arithmetic in the prune
    # cutoff, a non-positive value disables pruning (the db layer guards it)
    retention_days = max(0, min(3650, _cfg_int(db, "memory_retention_days", settings.memory_retention_days)))
    sandbox_days = max(0, min(3650, _cfg_int(db, "sandbox_ttl_days", settings.sandbox_ttl_days)))
    counts = db.prune_history(retention_days)
    workflows = db.prune_workflows(retention_days)
    chats_pruned = db.prune_old_dm_chats(retention_days)
    secret_markers = db.prune_secret_threads(retention_days)
    ping_rows = db.prune_ping_data(90)
    kv_rows = db.prune_ephemeral_kv(retention_days)
    aux = db.prune_aux_tables(retention_days)
    from bot.features import dm_chats

    dm_chats.prune_secret()
    removed = _manager(settings).prune_stale(sandbox_days)
    backups = 0
    cutoff = time.time() - 7 * 86400
    for path in settings.data_dir.glob("bot.db.bak.*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                backups += 1
        except OSError:
            continue
    if (
        counts["messages"]
        or counts["vectors"]
        or counts["recap_entries"]
        or counts["feedback"]
        or aux["notes"]
    ):
        db.vacuum()
    return {
        "messages": counts["messages"],
        "vectors": counts["vectors"],
        "usage_rows": counts["usage"],
        "recap_entries": counts["recap_entries"],
        "feedback": counts["feedback"],
        "reminders": workflows["reminders"],
        "scheduled_tasks": workflows["scheduled_tasks"],
        "pending_actions": workflows["pending_actions"],
        "anchor_proposals": workflows["anchor_proposals"],
        "expired_bans": workflows["bans"],
        "access_requests": workflows["access_requests"],
        "sandboxes": len(removed),
        "backups": backups,
        "dm_chats": chats_pruned,
        "secret_markers": secret_markers,
        "ping_police": ping_rows,
        "kv_keys": kv_rows,
        "member_events": aux["member_events"],
        "message_counts": aux["message_counts"],
        "bot_threads": aux["bot_threads"],
        "closed_polls": aux["closed_polls"],
        "emoji_uploads": aux["emoji_uploads"],
        "notes": aux["notes"],
    }


def storage_report(settings: Settings, db: Database | None = None) -> str:
    db_path = settings.db_path
    db_size = db_path.stat().st_size if db_path.exists() else 0
    manager = _manager(settings)
    sandboxes = manager.list()
    sandbox_size = _dir_size(settings.sandbox_dir)
    browser_size = _dir_size(settings.browser_dir)
    logs_size = _dir_size(settings.log_dir)
    data_size = _dir_size(settings.data_dir)
    try:
        free = shutil.disk_usage(settings.data_dir).free
    except OSError:
        free = 0
    retention_days = _cfg_int(db, "memory_retention_days", settings.memory_retention_days)
    sandbox_days = _cfg_int(db, "sandbox_ttl_days", settings.sandbox_ttl_days)
    return "\n".join(
        [
            "*storage*",
            f"• data: {_human(data_size)}",
            f"• bot.db: {_human(db_size)}",
            f"• sandboxes: {len(sandboxes)} · {_human(sandbox_size)}",
            f"• browser: {_human(browser_size)}",
            f"• logs: {_human(logs_size)}",
            f"• free disk: {_human(free)}",
            f"• retention: history {retention_days}d · sandboxes {sandbox_days}d",
        ]
    )


async def tick() -> None:
    global _last_day
    settings = runtime_settings()
    if runtime_db() is None or settings is None:
        return
    today = datetime.now(tzinfo()).date().isoformat()
    if today == _last_day:
        return
    try:
        # VACUUM, deletes and directory pruning are synchronous and can stall
        # the event loop for seconds on a large database.
        result = await asyncio.to_thread(prune_now, runtime_db(), settings)
    except Exception:
        logger.exception("storage prune failed")
        return
    _last_day = today
    if any(result.values()):
        logger.info("storage prune: %s", result)
    try:
        free = await asyncio.to_thread(lambda: shutil.disk_usage(settings.data_dir).free)
    except OSError:
        return
    min_free = _cfg_float(runtime_db(), "storage_min_free_gb", settings.storage_min_free_gb)
    if free < min_free * 1024**3:
        logger.warning("low disk: %s free", _human(free))


def runtime_db() -> Database | None:
    from bot.runtime import runtime

    return runtime.db


def runtime_settings() -> Settings | None:
    from bot.runtime import runtime

    return runtime.settings
