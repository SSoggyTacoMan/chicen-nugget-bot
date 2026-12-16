from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.ai.gate import SafetyVerdict
from bot.ai.tools import Toolbox, ToolContext
from bot.runtime import runtime


def _png(size=(8, 8), color=(255, 0, 0, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _settings():
    return SimpleNamespace(
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="none",
        ai_image_cost_usd=0.04,
        image_allowed=lambda user_id: True,
        slack_bot_token="xoxb-test",
        slack_user_cookie=None,
    )


def _ctx(**overrides) -> ToolContext:
    defaults = {
        "db": MagicMock(),
        "settings": _settings(),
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


def _run_tool(args, ctx, *, generate=None):
    box = Toolbox(ctx.settings)
    calls = []
    if generate is None:
        async def generate(prompt, ratio, reference_images=None):
            calls.append((prompt, ratio, reference_images))
            return _png(color=(0, 255, 0, 255)), "image/png"
    gate = SimpleNamespace(
        review=AsyncMock(return_value=SafetyVerdict(allowed=True))
    )
    old = (runtime.gate, runtime.budget, runtime.settings, runtime.db)
    runtime.gate, runtime.budget, runtime.settings, runtime.db = (
        gate,
        None,
        ctx.settings,
        ctx.db,
    )
    try:
        from bot.features import ai_commands

        with patch.object(
            ai_commands, "_generate_image", new=generate
        ):
            out = asyncio.run(box.execute("generate_image", args, ctx))
        return out, calls
    finally:
        runtime.gate, runtime.budget, runtime.settings, runtime.db = old


def test_generate_image_edits_the_callers_slack_profile_picture():
    source = _png(size=(16, 16), color=(1, 2, 3, 255))
    user = {
        "id": "U12345678",
        "name": "maaren",
        "profile": {
            "display_name": "maaren",
            "image_192": "https://avatars.slack-edge.com/a-192.png",
            "image_512": "https://avatars.slack-edge.com/a-512.png",
        },
    }
    ctx = _ctx()
    with patch(
        "bot.ai.tools.user_info", new=AsyncMock(return_value=user)
    ), patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ):
        out, calls = _run_tool(
            {
                "prompt": "add a santa hat to my pfp",
                "reference_images": ["me"],
            },
            ctx,
        )
    assert "successfully edited" in out
    assert calls == [
        ("add a santa hat to my pfp", "1:1", [(source, "image/png")])
    ]
    upload = ctx.client.files_upload_v2.await_args.kwargs
    assert upload["channel"] == "C_HERE"
    assert upload["thread_ts"] == "1.0"
    assert upload["filename"].startswith("nugget-")
    assert ":art: edited:" in upload["initial_comment"]
    assert "add a santa hat to my pfp" in upload["initial_comment"]


def test_generate_image_edits_a_slack_file_id():
    source = _png(size=(16, 16), color=(4, 5, 6, 255))
    ctx = _ctx()
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "name": "pfp.png",
                "mimetype": "image/png",
                "size": len(source),
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
                "channels": ["C_HERE"],
            }
        }
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ) as download:
        out, calls = _run_tool(
            {"prompt": "make it black and white", "reference_images": ["F0123ABCD"]},
            ctx,
        )
    assert "successfully edited" in out
    ctx.client.files_info.assert_awaited_once_with(file="F0123ABCD")
    assert calls[0][2] == [(source, "image/png")]
    headers = download.await_args.kwargs["headers"]
    assert headers == {"Authorization": "Bearer xoxb-test"}


def test_generate_image_edits_a_slack_file_url():
    source = _png(size=(16, 16), color=(14, 15, 16, 255))
    ctx = _ctx()
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "name": "pfp.png",
                "mimetype": "image/png",
                "size": len(source),
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
                "channels": ["C_HERE"],
            }
        }
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ):
        out, calls = _run_tool(
            {
                "prompt": "add a hat",
                "reference_images": [
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ],
            },
            ctx,
        )
    assert "successfully edited" in out
    ctx.client.files_info.assert_awaited_once_with(file="F0123ABCD")
    assert calls[0][2] == [(source, "image/png")]


def test_generate_image_rejects_a_slack_file_from_another_channel():
    ctx = _ctx()
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "mimetype": "image/png",
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
                "channels": ["C_OTHER"],
            }
        }
    )
    out, calls = _run_tool(
        {"prompt": "edit it", "reference_images": ["F0123ABCD"]}, ctx
    )
    assert "isn't shared in this conversation" in out
    assert calls == [] and not ctx.client.files_upload_v2.called


def test_generate_image_rejects_a_slack_file_without_channel_metadata():
    ctx = _ctx()
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "mimetype": "image/png",
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
            }
        }
    )
    out, calls = _run_tool(
        {"prompt": "edit it", "reference_images": ["F0123ABCD"]}, ctx
    )
    assert "couldn't be verified" in out
    assert calls == [] and not ctx.client.files_upload_v2.called


def test_generate_image_reference_editing_is_owner_admin_only():
    ctx = _ctx(is_owner=False, is_admin=False)
    out, calls = _run_tool(
        {"prompt": "add a hat to my pfp", "reference_images": ["me"]}, ctx
    )
    assert "only for the owner/admin" in out
    assert calls == [] and not ctx.client.files_upload_v2.called


def test_generate_image_limits_and_validates_reference_inputs():
    ctx = _ctx()
    out, calls = _run_tool(
        {"prompt": "edit", "reference_images": ["me"] * 5}, ctx
    )
    assert "up to 4 reference images" in out
    assert calls == []
    out, calls = _run_tool(
        {"prompt": "edit", "reference_images": {"url": "https://example.com/a.png"}},
        ctx,
    )
    assert "must be a list" in out
    assert calls == []
    out, calls = _run_tool(
        {"prompt": "edit", "reference_images": [123]}, ctx
    )
    assert "must be strings" in out
    assert calls == []


def test_generate_image_edits_an_attached_image():
    source = _png(size=(16, 16), color=(7, 8, 9, 255))
    ctx = _ctx(message_ts="2.0", thread_ts="1.0")
    ctx.client.conversations_history = AsyncMock(
        return_value={
            "messages": [
                {
                    "ts": "2.0",
                    "files": [
                        {
                            "id": "F0123ABCD",
                            "name": "screenshot.png",
                            "mimetype": "image/png",
                            "size": len(source),
                            "url_private_download": (
                                "https://files.slack.com/files-pri/T1-F0123ABCD/"
                                "download/screenshot.png"
                            ),
                        }
                    ],
                }
            ]
        }
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ):
        out, calls = _run_tool(
            {"prompt": "add a christmas hat", "reference_images": ["attached"]},
            ctx,
        )
    assert "successfully edited" in out
    assert calls[0][2] == [(source, "image/png")]


def test_generate_image_finds_the_latest_image_in_the_thread():
    root = _png(size=(16, 16), color=(10, 11, 12, 255))
    ctx = _ctx(message_ts="2.0", thread_ts="1.0")

    async def history(**kwargs):
        if kwargs.get("latest") == "2.0":
            return {"messages": [{"ts": "2.0", "text": "use that pfp to do it"}]}
        return {"messages": [{"ts": "1.0", "text": "add a hat to my pfp"}]}

    ctx.client.conversations_history = AsyncMock(side_effect=history)
    ctx.client.conversations_replies = AsyncMock(
        return_value={
            "messages": [
                {"ts": "1.0", "text": "add a hat to my pfp"},
                {
                    "ts": "1.5",
                    "bot_id": "B_BOT",
                    "files": [
                        {
                            "id": "F0PFP",
                            "name": "U_OWNER-pfp.png",
                            "mimetype": "image/png",
                            "size": len(root),
                            "url_private_download": (
                                "https://files.slack.com/files-pri/T1-F0PFP/download/pfp.png"
                            ),
                        }
                    ],
                },
                {"ts": "2.0", "text": "use that pfp to do it"},
            ]
        }
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, root, {})),
    ):
        out, calls = _run_tool(
            {"prompt": "add a santa hat", "reference_images": ["attached"]},
            ctx,
        )
    assert "successfully edited" in out
    assert calls[0][2] == [(root, "image/png")]


def test_generate_image_edits_a_public_image_url():
    source = _png(size=(16, 16), color=(13, 14, 15, 255))
    ctx = _ctx()
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ):
        out, calls = _run_tool(
            {
                "prompt": "put a crown on this",
                "reference_images": ["https://example.com/cat.png"],
            },
            ctx,
        )
    assert "successfully edited" in out
    assert calls[0][2] == [(source, "image/png")]


def test_generate_image_reports_a_bad_reference_without_calling_the_model():
    ctx = _ctx()
    ctx.client.conversations_history = AsyncMock(return_value={})
    ctx.client.conversations_replies = AsyncMock(return_value={})
    out, calls = _run_tool(
        {"prompt": "edit this", "reference_images": ["attached"]}, ctx
    )
    assert "no image is attached" in out
    assert calls == []
    assert not ctx.client.files_upload_v2.called


def test_generate_image_provider_error_does_not_echo_response_body():
    async def broken(prompt, ratio, reference_images=None):
        from bot.features.ai_commands import ImageError

        raise ImageError(400, "RAW PROVIDER RESPONSE BODY")

    ctx = _ctx()
    user = {
        "id": "U12345678",
        "profile": {"image_512": "https://avatars.slack-edge.com/a-512.png"},
    }
    with patch(
        "bot.ai.tools.user_info", new=AsyncMock(return_value=user)
    ), patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, _png(), {})),
    ):
        out, _ = _run_tool(
            {"prompt": "make an image", "reference_images": ["me"]},
            ctx,
            generate=broken,
        )
    assert "RAW PROVIDER RESPONSE BODY" not in out
    assert "image generation failed" in out


def test_generate_image_file_lookup_falls_back_to_other_clients():
    source = _png(size=(16, 16), color=(7, 8, 9, 255))
    bot_client = AsyncMock()
    bot_client.files_info = AsyncMock(side_effect=RuntimeError("missing_scope"))
    ctx = _ctx(bot_client=bot_client)
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "name": "pfp.png",
                "mimetype": "image/png",
                "size": len(source),
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
                "channels": ["C_HERE"],
            }
        }
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, source, {})),
    ):
        out, calls = _run_tool(
            {"prompt": "edit", "reference_images": ["F0123ABCD"]}, ctx
        )
    assert "successfully edited" in out
    bot_client.files_info.assert_awaited_once_with(file="F0123ABCD")
    ctx.client.files_info.assert_awaited_once_with(file="F0123ABCD")
    assert calls[0][2] == [(source, "image/png")]


def test_generate_image_download_retries_cookie_after_non_image_response():
    source = _png(size=(16, 16), color=(2, 3, 4, 255))
    ctx = _ctx()
    ctx.settings.slack_user_cookie = None
    ctx.settings.slack_web_cookie = "web-cookie"
    ctx.client.files_info = AsyncMock(
        return_value={
            "file": {
                "id": "F0123ABCD",
                "name": "pfp.png",
                "mimetype": "image/png",
                "size": len(source),
                "url_private_download": (
                    "https://files.slack.com/files-pri/T1-F0123ABCD/download/pfp.png"
                ),
                "channels": ["C_HERE"],
            }
        }
    )
    download = AsyncMock(
        side_effect=[(200, b"<html>login</html>", {}), (200, source, {})]
    )
    with patch("bot.ai.tools._download_capped", new=download):
        out, calls = _run_tool(
            {"prompt": "edit", "reference_images": ["F0123ABCD"]}, ctx
        )
    assert "successfully edited" in out
    assert download.await_count == 2
    assert download.await_args_list[0].kwargs["headers"] == {
        "Authorization": "Bearer xoxb-test"
    }
    assert download.await_args_list[1].kwargs["headers"] == {
        "Cookie": "d=web-cookie"
    }
    assert calls[0][2] == [(source, "image/png")]


def test_generate_image_user_cookie_takes_precedence_over_web_cookie():
    source = _png(size=(8, 8))
    ctx = _ctx()
    ctx.settings.slack_user_cookie = "user-cookie"
    ctx.settings.slack_web_cookie = "web-cookie"
    download = AsyncMock(
        side_effect=[(200, b"<html>login</html>", {}), (200, source, {})]
    )
    with patch("bot.ai.tools._download_capped", new=download):
        box = Toolbox(ctx.settings)
        asyncio.run(
            box._download_reference_slack_file(
                {
                    "name": "x.png",
                    "url_private_download": "https://files.slack.com/files-pri/T1-F1/download/x.png",
                },
                ctx,
            )
        )
    assert download.await_args_list[1].kwargs["headers"] == {
        "Cookie": "d=user-cookie"
    }


def test_generate_image_reports_format_error_after_all_auth_attempts():
    ctx = _ctx()
    ctx.settings.slack_user_cookie = None
    ctx.settings.slack_web_cookie = "web-cookie"
    download = AsyncMock(
        side_effect=[(200, b"<html>", {}), (200, b"<html>", {})]
    )
    with patch("bot.ai.tools._download_capped", new=download):
        box = Toolbox(ctx.settings)
        with pytest.raises(ValueError, match="isn't a png"):
            asyncio.run(
                box._download_reference_slack_file(
                    {
                        "name": "notes.png",
                        "url_private_download": "https://files.slack.com/files-pri/T1-F1/download/notes.png",
                    },
                    ctx,
                )
            )
    assert download.await_count == 2


def test_generate_image_paginates_thread_replies_for_attached_image():
    image = _png(size=(16, 16), color=(9, 8, 7, 255))
    ctx = _ctx(message_ts="2.0", thread_ts="1.0")
    ctx.client.conversations_history = AsyncMock(
        side_effect=lambda **kwargs: {
            "messages": [{"ts": kwargs.get("latest"), "text": "no image here"}]
        }
    )
    ctx.client.conversations_replies = AsyncMock(
        side_effect=[
            {
                "messages": [{"ts": "1.5", "text": "still no image"}],
                "response_metadata": {"next_cursor": "page2"},
            },
            {
                "messages": [
                    {
                        "ts": "1.2",
                        "bot_id": "B_BOT",
                        "files": [
                            {
                                "id": "F0PAGE2",
                                "name": "image.png",
                                "mimetype": "image/png",
                                "size": len(image),
                                "url_private_download": (
                                    "https://files.slack.com/files-pri/T1-F0PAGE2/download/image.png"
                                ),
                            }
                        ],
                    }
                ]
            },
        ]
    )
    with patch(
        "bot.ai.tools._download_capped",
        new=AsyncMock(return_value=(200, image, {})),
    ):
        out, calls = _run_tool(
            {"prompt": "edit", "reference_images": ["attached"]}, ctx
        )
    assert "successfully edited" in out
    assert ctx.client.conversations_replies.await_count == 2
    assert ctx.client.conversations_replies.await_args_list[1].kwargs["cursor"] == "page2"
    assert calls[0][2] == [(image, "image/png")]


def test_generate_image_attached_pagination_prefers_newest_image_across_pages():
    old_image = _png(size=(8, 8), color=(1, 0, 0, 255))
    new_image = _png(size=(8, 8), color=(0, 1, 0, 255))
    ctx = _ctx(message_ts="2.0", thread_ts="1.0")
    ctx.client.conversations_history = AsyncMock(
        side_effect=lambda **kwargs: {
            "messages": [{"ts": kwargs.get("latest"), "text": "no image here"}]
        }
    )
    ctx.client.conversations_replies = AsyncMock(
        side_effect=[
            {
                "messages": [
                    {
                        "ts": "1.2",
                        "files": [
                            {
                                "id": "FOLD",
                                "name": "old.png",
                                "mimetype": "image/png",
                                "size": len(old_image),
                                "url_private_download": (
                                    "https://files.slack.com/files-pri/T1-FOLD/download/old.png"
                                ),
                            }
                        ],
                    }
                ],
                "response_metadata": {"next_cursor": "page2"},
            },
            {
                "messages": [
                    {
                        "ts": "1.5",
                        "files": [
                            {
                                "id": "FNEW",
                                "name": "new.png",
                                "mimetype": "image/png",
                                "size": len(new_image),
                                "url_private_download": (
                                    "https://files.slack.com/files-pri/T1-FNEW/download/new.png"
                                ),
                            }
                        ],
                    }
                ]
            },
        ]
    )
    download = AsyncMock(return_value=(200, new_image, {}))
    with patch("bot.ai.tools._download_capped", new=download):
        box = Toolbox(ctx.settings)
        asyncio.run(box._reference_from_attached(ctx))
    assert download.call_args.args[1].endswith("/new.png")
