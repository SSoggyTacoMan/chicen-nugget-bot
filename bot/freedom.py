"""Optional client for the self-hosted freedom.to API.

The account may be shared, so start/end operations only ever target devices on
FREEDOM_DEVICE_NAMES; never "all devices". If the allowlist is empty, sessions
cannot be started.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from bot.runtime import runtime
from bot.utils.text import inline_code

logger = logging.getLogger(__name__)


def _base() -> str:
    return str(getattr(runtime.settings, "freedom_api_base", "") or "").rstrip("/")


def _key() -> str:
    return str(getattr(runtime.settings, "freedom_api_key", "") or "")


def configured() -> bool:
    return bool(_base() and _key())


def allowed_names() -> frozenset[str]:
    return frozenset(
        name.strip().lower()
        for name in (getattr(runtime.settings, "freedom_device_names", ()) or ())
        if name.strip()
    )


async def _call(
    method: str, path: str, payload: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if not configured():
        return None
    headers = {"Authorization": f"Bearer {_key()}"}
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as http:
            response = await http.request(
                method, _base() + path, json=payload
            )
            if response.status_code >= 400:
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                error = body.get("error") if isinstance(body, dict) else None
                logger.info(
                    "freedom %s %s failed: %s", method, path, error or response.status_code
                )
                return {"error": error or {"message": f"HTTP {response.status_code}"}}
            if not response.text.strip():
                return {}
            data = response.json()
    except Exception:  # noqa: BLE001
        logger.warning("freedom %s %s failed", method, path, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


async def devices() -> list[dict[str, Any]] | None:
    data = await _call("GET", "/api/devices")
    return list(data.get("devices") or []) if data and not data.get("error") else None


async def sessions() -> dict[str, Any] | None:
    return await _call("GET", "/api/sessions")


async def schedules() -> dict[str, Any] | None:
    return await _call("GET", "/api/schedules")


async def start_session(
    duration_minutes: int, device_ids: list[int]
) -> dict[str, Any] | None:
    return await _call(
        "POST",
        "/api/sessions",
        {
            "duration_minutes": max(1, min(480, int(duration_minutes))),
            "block_everything": True,
            "device_ids": device_ids,
        },
    )


async def end_session(session_id: int) -> dict[str, Any] | None:
    return await _call("DELETE", f"/api/sessions/{int(session_id)}")


async def delete_schedule(schedule_id: int) -> dict[str, Any] | None:
    return await _call("DELETE", f"/api/schedules/{int(schedule_id)}")


async def mine_devices() -> tuple[dict[int, dict[str, Any]] | None, str]:
    rows = await devices()
    if rows is None:
        return None, "couldn't reach freedom to look up devices."
    wanted = allowed_names()
    if not wanted:
        return {}, "FREEDOM_DEVICE_NAMES is empty; refusing to target any device."
    mine = {
        int(device["id"]): device
        for device in rows
        if str(device.get("name") or "").strip().lower() in wanted
        and device.get("id") is not None
    }
    if not mine:
        return {}, "none of the allowlisted devices were found in freedom."
    return mine, ""


def resolve_device_ids(requested: list[Any], mine: dict[int, dict[str, Any]]) -> list[int] | str:
    if not requested:
        return list(mine)
    resolved: list[int] = []
    for item in requested:
        key = str(item).strip().lower()
        match = next(
            (
                device_id
                for device_id, device in mine.items()
                if str(device_id) == key
                or str(device.get("name") or "").strip().lower() == key
            ),
            None,
        )
        if match is None:
            return f"`{inline_code(str(item))}` is not on the FREEDOM_DEVICE_NAMES allowlist."
        resolved.append(match)
    return resolved


def my_items(data: dict[str, Any] | None, keys: tuple[str, ...], mine: set[int]) -> list[dict[str, Any]]:
    if not data or data.get("error"):
        return []
    found = []
    for key in keys:
        for item in data.get(key) or []:
            ids = {int(value) for value in item.get("device_ids") or [] if value is not None}
            if ids and ids <= mine:
                found.append(item)
    return found


__all__ = [
    "allowed_names",
    "configured",
    "delete_schedule",
    "devices",
    "end_session",
    "mine_devices",
    "my_items",
    "resolve_device_ids",
    "schedules",
    "sessions",
    "start_session",
]
