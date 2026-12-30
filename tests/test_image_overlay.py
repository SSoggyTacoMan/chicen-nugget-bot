from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.ai import image_overlay
from bot.ai.tools import ToolContext, Toolbox


def _png(size=(100, 100), color=(255, 0, 0, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _pixel(raw: bytes, xy=(0, 0)):
    with Image.open(io.BytesIO(raw)) as image:
        return image.convert("RGBA").getpixel(xy)


def _ctx(**overrides) -> ToolContext:
    defaults = {
        "db": MagicMock(),
        "settings": MagicMock(),
        "client": AsyncMock(),
        "user_client": None,
        "bot_user_id": "U_BOT",
        "user_id": "U_OWNER",
        "channel_id": "C_HERE",
        "thread_ts": "1.0",
        "is_dm": False,
        "is_owner": True,
        "is_admin": True,
        "approval_token": "test",
        "message_ts": "1.0",
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_composite_defaults_to_top_centered_45_percent_width():
    base = _png(color=(255, 0, 0, 255))
    overlay = _png(size=(20, 20), color=(0, 0, 255, 255))
    out, width, height = image_overlay.composite_images(base, overlay)
    assert (width, height) == (100, 100)
    assert _pixel(out, (27, 0))[2] > 200
    assert _pixel(out, (0, 0))[0] > 200
    assert _pixel(out, (27, 0))[0] < 50


def test_composite_position_and_opacity_and_flip():
    base = _png(color=(255, 0, 0, 255))
    overlay = _png(size=(10, 10), color=(0, 0, 255, 255))
    out, _, _ = image_overlay.composite_images(
        base, overlay, position="bottom-right", width_percent=20
    )
    assert _pixel(out, (99, 99))[2] > 200
    assert _pixel(out, (79, 79))[0] > 200

    translucent, _, _ = image_overlay.composite_images(
        base, overlay, position="center", width_percent=20, opacity=0.5
    )
    pixel = _pixel(translucent, (49, 49))
    assert 100 < pixel[0] < 160
    assert 100 < pixel[2] < 160

    split = io.BytesIO()
    split_img = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    split_img.putpixel((0, 0), (255, 0, 0, 255))
    split_img.putpixel((0, 1), (255, 0, 0, 255))
    split_img.putpixel((1, 0), (0, 255, 0, 255))
    split_img.putpixel((1, 1), (0, 255, 0, 255))
    split_img.save(split, format="PNG")
    flipped, _, _ = image_overlay.composite_images(
        base,
        split.getvalue(),
        position="center",
        width_percent=20,
        flip_horizontal=True,
    )
    assert _pixel(flipped, (41, 41))[1] > 200
    assert _pixel(flipped, (59, 41))[0] > 200


def test_composite_validates_arguments():
    base = _png()
    overlay = _png()
    with pytest.raises(image_overlay.OverlayError, match="position"):
        image_overlay.composite_images(base, overlay, position="middle")
    with pytest.raises(image_overlay.OverlayError, match="width_percent"):
        image_overlay.composite_images(base, overlay, width_percent=0)
    with pytest.raises(image_overlay.OverlayError, match="opacity"):
        image_overlay.composite_images(base, overlay, opacity=2)
    with pytest.raises(image_overlay.OverlayError, match="outside"):
        image_overlay.composite_images(base, overlay, x_percent=500)


def test_composite_rejects_extreme_aspect_ratio_resize():
    base = _png()
    tall = io.BytesIO()
    Image.new("RGBA", (1, 5000), (0, 0, 255, 255)).save(tall, format="PNG")
    with pytest.raises(image_overlay.OverlayError, match="too large|extreme"):
        image_overlay.composite_images(base, tall.getvalue(), width_percent=45)


def test_composite_supports_rotation_clipping_and_zero_opacity():
    base = _png(color=(255, 0, 0, 255))
    overlay = _png(size=(20, 20), color=(0, 0, 255, 255))
    clipped, _, _ = image_overlay.composite_images(
        base, overlay, x_percent=-5, y_percent=-5, width_percent=20
    )
    assert _pixel(clipped, (0, 0))[2] > 200

    invisible, _, _ = image_overlay.composite_images(
        base, overlay, position="center", width_percent=20, opacity=0
    )
    assert _pixel(invisible, (49, 49))[0] > 200
    assert _pixel(invisible, (49, 49))[2] < 50

    rotated, width, height = image_overlay.composite_images(
        base, overlay, position="center", width_percent=20, rotate_degrees=45
    )
    assert (width, height) == (100, 100)
    assert rotated


def test_composite_rejects_too_large_rotation(monkeypatch):
    monkeypatch.setattr(image_overlay, "MAX_OVERLAY_SIDE", 50)
    base = _png()
    overlay = _png(size=(40, 40), color=(0, 0, 255, 255))
    with pytest.raises(image_overlay.OverlayError, match="too large"):
        image_overlay.composite_images(
            base, overlay, width_percent=40, rotate_degrees=45
        )


def test_svg_detection_and_safety():
    assert image_overlay.looks_like_svg(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert image_overlay.looks_like_svg(b'<?xml version="1.0"?><svg></svg>')
    assert image_overlay.looks_like_svg(
        b"<?xml version='1.0'?><!-- " + b"x" * 3000 + b" --><svg></svg>"
    )
    assert not image_overlay.looks_like_svg(_png())
    image_overlay.validate_svg(b"<svg></svg>")
    with pytest.raises(image_overlay.OverlayError, match="unsafe"):
        image_overlay.validate_svg(b"<svg><script>alert(1)</script></svg>")
    with pytest.raises(image_overlay.OverlayError, match="too large"):
        image_overlay.validate_svg(b"<svg>" + b"x" * image_overlay.MAX_OVERLAY_BYTES + b"</svg>")


def test_svg_route_filter_only_allows_local_schemes():
    assert image_overlay._svg_request_allowed("data:image/svg+xml;base64,abc")
    assert image_overlay._svg_request_allowed("about:blank")
    assert image_overlay._svg_request_allowed("blob:https://example.com/id")
    for blocked in (
        "http://example.com/x.png",
        "https://example.com/x.png",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "ws://example.com/x",
    ):
        assert not image_overlay._svg_request_allowed(blocked)


def test_emoji_target_detection_handles_keycaps_and_markup():
    from bot.ai.tools import _looks_like_emoji_target

    assert _looks_like_emoji_target(":santa:")
    assert _looks_like_emoji_target("<:santa:12345>")
    assert _looks_like_emoji_target("1️⃣")
    assert _looks_like_emoji_target("🎅")
    assert not _looks_like_emoji_target("me")
    assert not _looks_like_emoji_target("@maaren")


def test_overlay_image_tool_uses_an_emoji_without_the_image_model():
    base = _png(color=(255, 0, 0, 255))
    sticker = _png(size=(20, 20), color=(0, 0, 255, 255))
    user = {
        "id": "U_OWNER",
        "profile": {"image_512": "https://avatars.slack-edge.com/a-512.png"},
    }
    ctx = _ctx()
    box = Toolbox(MagicMock())
    with patch(
        "bot.ai.tools.user_info", new=AsyncMock(return_value=user)
    ), patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, base, {})),
    ), patch(
        "bot.ai.tools.emoji_export.export_emoji",
        new=AsyncMock(
            return_value=SimpleNamespace(png=sticker, name="santa")
        ),
    ) as export:
        out = asyncio.run(
            box.execute(
                "overlay_image",
                {"base": "me", "overlay": ":santa:"},
                ctx,
            )
        )
    assert "successfully overlaid locally" in out
    export.assert_awaited_once()
    upload = ctx.client.files_upload_v2.await_args.kwargs
    assert upload["filename"].startswith("nugget-overlay-")
    assert ":santa:" in upload["initial_comment"]
    uploaded = upload["file"]
    assert _pixel(uploaded, (27, 0))[2] > 200


def test_overlay_image_tool_rasterizes_svg_overlays():
    base = _png(color=(255, 0, 0, 255))
    sticker = _png(size=(20, 20), color=(0, 255, 0, 255))
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
    user = {
        "id": "U_OWNER",
        "profile": {"image_512": "https://avatars.slack-edge.com/a-512.png"},
    }

    async def download(http, url, max_bytes, headers=None, params=None):
        if "avatar" in url:
            return 200, base, {}
        return 200, svg, {}

    ctx = _ctx()
    box = Toolbox(MagicMock())
    with patch(
        "bot.ai.tools.user_info", new=AsyncMock(return_value=user)
    ), patch(
        "bot.ai.tools._download_capped", new=AsyncMock(side_effect=download)
    ), patch(
        "bot.ai.tools.image_overlay.rasterize_svg",
        new=AsyncMock(return_value=sticker),
    ) as rasterize:
        out = asyncio.run(
            box.execute(
                "overlay_image",
                {
                    "base": "me",
                    "overlay": "https://example.com/hat.svg",
                    "position": "top",
                },
                ctx,
            )
        )
    assert "successfully overlaid locally" in out
    rasterize.assert_awaited_once_with(svg)


def test_overlay_image_tool_is_owner_only_and_validates_options():
    box = Toolbox(MagicMock())
    guest = asyncio.run(
        box.execute(
            "overlay_image",
            {"base": "me", "overlay": ":santa:"},
            _ctx(is_owner=False, is_admin=False),
        )
    )
    assert "only the owner" in guest

    ctx = _ctx()
    base = _png()
    with patch(
        "bot.ai.tools.Toolbox._resolve_reference_image",
        new=AsyncMock(return_value=(base, "image/png")),
    ), patch(
        "bot.ai.tools.Toolbox._resolve_overlay_source",
        new=AsyncMock(return_value=(base, "image/png", "image")),
    ):
        out = asyncio.run(
            box.execute(
                "overlay_image",
                {"base": "me", "overlay": "x", "position": "middle"},
                ctx,
            )
        )
    assert "position must be one of" in out
    assert not ctx.client.files_upload_v2.called


def test_stack_images_tiles_vertically_and_horizontally():
    red = _png(size=(20, 20), color=(255, 0, 0, 255))
    blue = _png(size=(20, 20), color=(0, 0, 255, 255))
    green = _png(size=(20, 20), color=(0, 255, 0, 255))

    out, width, height = image_overlay.stack_images([red, blue, green])
    assert (width, height) == (20, 60)
    assert _pixel(out, (10, 10))[0] > 200
    assert _pixel(out, (10, 30))[2] > 200
    assert _pixel(out, (10, 50))[1] > 200

    out, width, height = image_overlay.stack_images(
        [red, blue], direction="horizontal"
    )
    assert (width, height) == (40, 20)
    assert _pixel(out, (10, 10))[0] > 200
    assert _pixel(out, (30, 10))[2] > 200


def test_stack_images_centers_mixed_sizes():
    wide = _png(size=(40, 20), color=(255, 0, 0, 255))
    tall = _png(size=(20, 40), color=(0, 0, 255, 255))
    out, width, height = image_overlay.stack_images([wide, tall])
    assert (width, height) == (40, 60)
    # the narrower tile is centered: its first column stays transparent
    assert _pixel(out, (0, 50))[3] == 0
    assert _pixel(out, (19, 50))[2] > 200


def test_stack_images_validates_input():
    with pytest.raises(image_overlay.OverlayError, match="between 2"):
        image_overlay.stack_images([_png()])
    with pytest.raises(image_overlay.OverlayError, match="between 2"):
        image_overlay.stack_images(
            [_png() for _ in range(image_overlay.MAX_STACK_IMAGES + 1)]
        )
    with pytest.raises(image_overlay.OverlayError, match="direction"):
        image_overlay.stack_images([_png(), _png()], direction="diagonal")
    with pytest.raises(image_overlay.OverlayError, match="couldn't read"):
        image_overlay.stack_images([_png(), b"not an image"])
