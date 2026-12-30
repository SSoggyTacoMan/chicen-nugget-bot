"""Composite an image, emoji or SVG sticker onto another image locally.

This uses Pillow (and optionally headless Chromium for SVG) instead of an AI
image model, so overlaying a transparent PNG/emoji/SVG is free and fast.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import os
from typing import Any

from bot.utils.text import redact_error

logger = logging.getLogger(__name__)

MAX_IMAGE_PIXELS = 40_000_000
MAX_OVERLAY_PIXELS = 16_000_000
MAX_OVERLAY_SIDE = 16_384
MAX_OVERLAY_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 20 * 1024 * 1024
MAX_SVG_RENDER_SIZE = 1024
DEFAULT_WIDTH_PERCENT = 45.0
POSITIONS = (
    "top",
    "top-left",
    "top-right",
    "center",
    "bottom",
    "bottom-left",
    "bottom-right",
)
_SVG_BAD_TOKENS = (b"<script", b"<!entity", b"<foreignobject", b"javascript:")


class OverlayError(RuntimeError):
    """A user-facing reason the image could not be overlaid."""


def looks_like_svg(raw: bytes) -> bool:
    """True when ``raw`` looks like SVG XML rather than a raster image."""
    if not raw:
        return False
    head = raw[:65_536]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip()
    lower = head.lower()
    if lower.startswith(b"<svg"):
        return True
    if lower.startswith((b"<?xml", b"<!--", b"<!doctype")):
        return b"<svg" in lower
    return False


def _svg_request_allowed(url: str) -> bool:
    """Only local/data/blob documents may load while rendering an SVG."""
    return str(url).startswith(("data:", "blob:", "about:"))


def validate_svg(raw: bytes) -> None:
    if len(raw) > MAX_OVERLAY_BYTES:
        raise OverlayError("that SVG overlay is too large (max 8MB)")
    lower = raw.lower()
    for token in _SVG_BAD_TOKENS:
        if token in lower:
            raise OverlayError("that SVG uses unsupported or unsafe features")


def _number(
    value: Any,
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise OverlayError(f"{name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise OverlayError(f"{name} must be a number") from exc
    if not math.isfinite(number):
        raise OverlayError(f"{name} must be a finite number")
    if minimum is not None and number < minimum:
        raise OverlayError(f"{name} must be at least {minimum:g}")
    if maximum is not None and number > maximum:
        raise OverlayError(f"{name} must be at most {maximum:g}")
    return number


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _load_rgba(raw: bytes, label: str) -> Any:
    if not raw:
        raise OverlayError(f"{label} is empty")
    if len(raw) > MAX_OVERLAY_BYTES:
        raise OverlayError(f"{label} is too large (max 8MB)")
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(raw)) as image:
            try:
                image.seek(0)
            except Exception:  # noqa: BLE001 - single-frame images may reject seek
                pass
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise OverlayError(f"{label} has unreasonable dimensions")
            image.load()
            return image.convert("RGBA")
    except OverlayError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OverlayError(
            f"couldn't read {label}: {redact_error(str(exc), 160)}"
        ) from exc


def composite_images(
    base_raw: bytes,
    overlay_raw: bytes,
    *,
    position: str = "top",
    x_percent: Any = None,
    y_percent: Any = None,
    width_percent: Any = DEFAULT_WIDTH_PERCENT,
    rotate_degrees: Any = 0,
    opacity: Any = 1.0,
    flip_horizontal: Any = False,
) -> tuple[bytes, int, int]:
    """Return (png_bytes, width, height) with ``overlay_raw`` on ``base_raw``."""
    from PIL import Image

    base = _load_rgba(base_raw, "the base image")
    overlay = _load_rgba(overlay_raw, "the overlay image")
    pos = str(position or "top").strip().lower()
    if pos not in POSITIONS:
        raise OverlayError(
            "position must be one of: " + ", ".join(POSITIONS)
        )
    width_pct = _number(
        width_percent, "width_percent", DEFAULT_WIDTH_PERCENT, minimum=1, maximum=100
    )
    rotation = _number(rotate_degrees, "rotate_degrees", 0.0)
    alpha = _number(opacity, "opacity", 1.0, minimum=0.0, maximum=1.0)
    x_override = (
        _number(x_percent, "x_percent", 0.0) if x_percent is not None else None
    )
    y_override = (
        _number(y_percent, "y_percent", 0.0) if y_percent is not None else None
    )

    target_width = max(1, round(base.width * width_pct / 100.0))
    target_height = max(1, round(overlay.height * target_width / overlay.width))
    if (
        target_width > MAX_OVERLAY_SIDE
        or target_height > MAX_OVERLAY_SIDE
        or target_width * target_height > MAX_OVERLAY_PIXELS
    ):
        raise OverlayError(
            "overlay is too large at that width; reduce width_percent or use "
            "a less extreme aspect ratio"
        )
    overlay = overlay.resize(
        (target_width, target_height), Image.Resampling.LANCZOS
    )
    if _bool(flip_horizontal):
        overlay = overlay.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if rotation:
        radians = math.radians(rotation)
        cos_a, sin_a = abs(math.cos(radians)), abs(math.sin(radians))
        rotated_w = math.ceil(overlay.width * cos_a + overlay.height * sin_a)
        rotated_h = math.ceil(overlay.width * sin_a + overlay.height * cos_a)
        if (
            rotated_w > MAX_OVERLAY_SIDE
            or rotated_h > MAX_OVERLAY_SIDE
            or rotated_w * rotated_h > MAX_OVERLAY_PIXELS
        ):
            raise OverlayError("the rotated overlay is too large to composite safely")
        overlay = overlay.rotate(
            -rotation,
            resample=Image.Resampling.BICUBIC,
            expand=True,
        )
    if alpha < 1.0:
        channel = overlay.getchannel("A")
        overlay.putalpha(
            channel.point(lambda value: max(0, min(255, round(value * alpha))))
        )

    if pos == "top":
        x, y = (base.width - overlay.width) // 2, 0
    elif pos == "top-left":
        x, y = 0, 0
    elif pos == "top-right":
        x, y = base.width - overlay.width, 0
    elif pos == "center":
        x = (base.width - overlay.width) // 2
        y = (base.height - overlay.height) // 2
    elif pos == "bottom":
        x = (base.width - overlay.width) // 2
        y = base.height - overlay.height
    elif pos == "bottom-left":
        x, y = 0, base.height - overlay.height
    else:  # bottom-right
        x = base.width - overlay.width
        y = base.height - overlay.height

    if x_override is not None:
        x = round(base.width * x_override / 100.0)
    if y_override is not None:
        y = round(base.height * y_override / 100.0)

    left, top = max(0, x), max(0, y)
    right = min(base.width, x + overlay.width)
    bottom = min(base.height, y + overlay.height)
    if right <= left or bottom <= top:
        raise OverlayError("the overlay would be completely outside the base image")
    cropped = overlay.crop((left - x, top - y, right - x, bottom - y))
    base.alpha_composite(cropped, (left, top))

    output = io.BytesIO()
    base.save(output, format="PNG", optimize=True)
    data = output.getvalue()
    if len(data) > MAX_OUTPUT_BYTES:
        raise OverlayError("the overlaid image is too large to upload")
    return data, base.width, base.height


MAX_STACK_IMAGES = 8
# Each tile is fitted into a square cell before tiling so mixed sizes still
# line up; emoji exports arrive at 512px and shrink to this.
_STACK_CELL = 256


def stack_images(
    parts: list[bytes], *, direction: str = "vertical"
) -> tuple[bytes, int, int]:
    """Tile decoded images into one transparent PNG, top-down or left-to-right."""
    from PIL import Image

    if not isinstance(parts, list) or not (2 <= len(parts) <= MAX_STACK_IMAGES):
        raise OverlayError(f"stack needs between 2 and {MAX_STACK_IMAGES} images")
    direction = str(direction or "vertical").strip().lower()
    if direction not in {"vertical", "horizontal"}:
        raise OverlayError("direction must be vertical or horizontal")
    tiles = []
    for index, raw in enumerate(parts):
        tile = _load_rgba(raw, f"image {index + 1}")
        tile.thumbnail((_STACK_CELL, _STACK_CELL), Image.Resampling.LANCZOS)
        tiles.append(tile)
    if direction == "vertical":
        width = max(tile.width for tile in tiles)
        height = sum(tile.height for tile in tiles)
    else:
        width = sum(tile.width for tile in tiles)
        height = max(tile.height for tile in tiles)
    if width * height > MAX_IMAGE_PIXELS:
        raise OverlayError("the stacked image is too large")
    canvas = Image.new("RGBA", (width, height))
    offset = 0
    for tile in tiles:
        if direction == "vertical":
            canvas.alpha_composite(tile, ((width - tile.width) // 2, offset))
            offset += tile.height
        else:
            canvas.alpha_composite(tile, (offset, (height - tile.height) // 2))
            offset += tile.width
    output = io.BytesIO()
    canvas.save(output, format="PNG", optimize=True)
    data = output.getvalue()
    if len(data) > MAX_OUTPUT_BYTES:
        raise OverlayError("the stacked image is too large to upload")
    return data, width, height


async def rasterize_svg(
    raw: bytes, *, max_size: int = MAX_SVG_RENDER_SIZE
) -> bytes:
    """Render SVG bytes to a transparent PNG using headless Chromium."""
    validate_svg(raw)
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001 - optional dependency
        raise OverlayError(
            "SVG overlays need Playwright/Chromium installed; use a PNG or emoji instead"
        ) from exc
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise OverlayError(
            "refusing to start chromium as root; run the bot as a non-root user"
        )

    encoded = base64.b64encode(raw).decode("ascii")
    html = (
        "<!doctype html><html><head><style>"
        "html,body{margin:0;padding:0;background:transparent;}"
        "img{display:block;}"
        "</style></head><body>"
        f'<img id="svg" src="data:image/svg+xml;base64,{encoded}" alt="">'
        "</body></html>"
    )
    playwright: Any = None
    browser: Any = None
    try:
        async with asyncio.timeout(25):
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(
                headless=True, args=["--disable-dev-shm-usage"]
            )
            context = await browser.new_context(
                viewport={"width": max_size, "height": max_size},
                device_scale_factor=1,
            )

            async def _block_remote(route: Any) -> None:
                url = str(route.request.url)
                if _svg_request_allowed(url):
                    await route.continue_()
                else:
                    await route.abort()

            await context.route("**/*", _block_remote)
            page = await context.new_page()
            await page.set_content(html, wait_until="load", timeout=10_000)
            data_url = await page.evaluate(
                """async (maxSize) => {
                    const img = document.getElementById('svg');
                    try { await img.decode(); }
                    catch (e) { throw new Error('could not decode SVG'); }
                    const w = img.naturalWidth || 512;
                    const h = img.naturalHeight || 512;
                    const scale = Math.min(1, maxSize / Math.max(w, h, 1));
                    const cw = Math.max(1, Math.round(w * scale));
                    const ch = Math.max(1, Math.round(h * scale));
                    const canvas = document.createElement('canvas');
                    canvas.width = cw;
                    canvas.height = ch;
                    const ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0, cw, ch);
                    return canvas.toDataURL('image/png');
                }""",
                max_size,
            )
            if not isinstance(data_url, str) or not data_url.startswith(
                "data:image/png;base64,"
            ):
                raise OverlayError("couldn't render that SVG overlay")
            rendered = base64.b64decode(
                data_url.split(",", 1)[1], validate=True
            )
            if not rendered:
                raise OverlayError("that SVG rendered empty")
            return rendered
    except OverlayError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OverlayError(
            f"couldn't render SVG overlay: {redact_error(str(exc), 160)}"
        ) from exc
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                logger.debug("failed to close SVG browser", exc_info=True)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:  # noqa: BLE001
                logger.debug("failed to stop SVG playwright", exc_info=True)


__all__ = [
    "DEFAULT_WIDTH_PERCENT",
    "MAX_IMAGE_PIXELS",
    "MAX_OVERLAY_BYTES",
    "MAX_OVERLAY_PIXELS",
    "MAX_OVERLAY_SIDE",
    "OverlayError",
    "POSITIONS",
    "composite_images",
    "looks_like_svg",
    "rasterize_svg",
    "validate_svg",
]
