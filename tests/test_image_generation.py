import asyncio
import base64
import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from bot.features import ai_commands
from bot.features.ai_commands import ImageError
from bot.runtime import runtime


def _png(size=(8, 8), color=(255, 0, 0, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_data_uri_image_is_decoded_and_validated():
    raw = _png()
    data = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    decoded, mime = ai_commands._decode_data_image(data)
    assert decoded == raw
    assert mime == "image/png"
    assert ai_commands._validate_generated_image(decoded, mime) == (raw, "image/png")


def test_non_image_output_is_rejected():
    with pytest.raises(ImageError):
        ai_commands._validate_generated_image(b"not an image", "image/png")


def test_oversized_data_uri_is_rejected(monkeypatch):
    monkeypatch.setattr(ai_commands, "MAX_IMAGE_BYTES", 16)
    data = "data:image/png;base64," + base64.b64encode(_png()).decode("ascii")
    with pytest.raises(ImageError):
        ai_commands._decode_data_image(data)


def test_prepare_reference_image_validates_type_and_size(monkeypatch):
    raw = _png()
    assert ai_commands._prepare_reference_image(raw, "pfp") == (raw, "image/png")
    with pytest.raises(ImageError):
        ai_commands._prepare_reference_image(b"not an image", "pfp")
    with pytest.raises(ImageError):
        ai_commands._prepare_reference_image(b"", "pfp")
    monkeypatch.setattr(ai_commands, "MAX_REFERENCE_IMAGE_BYTES", 16)
    with pytest.raises(ImageError):
        ai_commands._prepare_reference_image(raw, "pfp")


def test_generate_image_sends_reference_images_to_model():
    reference = _png(size=(4, 4), color=(0, 255, 0, 255))
    reference2 = _png(size=(4, 4), color=(0, 0, 255, 255))
    output = _png()
    response = SimpleNamespace(
        status_code=200,
        text="",
        json=lambda: {
            "choices": [
                {
                    "message": {
                        "images": [
                            {
                                "image_url": {
                                    "url": "data:image/png;base64,"
                                    + base64.b64encode(output).decode("ascii")
                                }
                            }
                        ]
                    }
                }
            ]
        },
    )
    captured = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, **kwargs):
            captured.update(kwargs)
            return _StreamResp(response)

    settings = SimpleNamespace(
        ai_base_url="https://ai.example/v1",
        ai_api_key="test",
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="none",
        ai_image_cost_usd=0.04,
    )
    old = (runtime.settings, runtime.db)
    runtime.settings, runtime.db = settings, None
    try:
        with patch.object(ai_commands.httpx, "AsyncClient", return_value=FakeClient()):
            image, mime = asyncio.run(
                ai_commands._generate_image(
                    "add a santa hat",
                    "1:1",
                    [(reference, "image/png"), (reference2, "image/png")],
                )
            )
        assert image == output
        assert mime == "image/png"
        content = captured["json"]["messages"][0]["content"]
        assert content[0] == {"type": "text", "text": "add a santa hat"}
        assert [part["type"] for part in content[1:]] == ["image_url", "image_url"]
        for part, expected in zip(content[1:], (reference, reference2)):
            data_url = part["image_url"]["url"]
            assert data_url.startswith("data:image/png;base64,")
            assert base64.b64decode(data_url.split(",", 1)[1]) == expected
    finally:
        runtime.settings, runtime.db = old


def test_generate_image_rejects_too_many_reference_images():
    ref = (_png(), "image/png")
    settings = SimpleNamespace(
        ai_base_url="https://ai.example/v1",
        ai_api_key="test",
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="none",
        ai_image_cost_usd=0.04,
    )
    old = (runtime.settings, runtime.db)
    runtime.settings, runtime.db = settings, None
    try:
        with pytest.raises(ImageError, match="up to 4 reference images"):
            asyncio.run(ai_commands._generate_image("edit", "1:1", [ref] * 5))
    finally:
        runtime.settings, runtime.db = old




class _StreamResp:
    """Async-CM stand-in for httpx's streaming response around a fake."""

    def __init__(self, response):
        self._response = response
        self.status_code = response.status_code
        self.headers = getattr(response, "headers", {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        import json as _json

        yield _json.dumps(self._response.json()).encode()


def test_generate_image_accepts_a_data_uri_response():
    raw = _png()
    response = SimpleNamespace(
        status_code=200,
        text="",
        json=lambda: {
            "choices": [
                {
                    "message": {
                        "images": [
                            {
                                "image_url": {
                                    "url": "data:image/png;base64,"
                                    + base64.b64encode(raw).decode("ascii")
                                }
                            }
                        ]
                    }
                }
            ]
        },
    )

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return response

        def stream(self, *args, **kwargs):
            return _StreamResp(response)

    settings = SimpleNamespace(
        ai_base_url="https://ai.example/v1",
        ai_api_key="test",
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="none",
        ai_image_cost_usd=0.04,
    )
    old = (runtime.settings, runtime.db)
    runtime.settings, runtime.db = settings, None
    try:
        with patch.object(ai_commands.httpx, "AsyncClient", return_value=FakeClient()):
            image, mime = asyncio.run(ai_commands._generate_image("a red square", "1:1"))
        assert image == raw
        assert mime == "image/png"
    finally:
        runtime.settings, runtime.db = old


def test_generate_image_accepts_a_remote_url():
    async def fake_download(url):
        return _png(), "image/webp"

    settings = SimpleNamespace(
        ai_base_url="https://ai.example/v1",
        ai_api_key="test",
        imagine_model="google/gemini-3.1-flash-image",
        imagine_fallback_model="none",
        ai_image_cost_usd=0.04,
    )
    response = SimpleNamespace(
        status_code=200,
        text="",
        json=lambda: {
            "choices": [
                {
                    "message": {
                        "images": [
                            {
                                "image_url": {
                                    "url": "https://cdn.example/generated.webp"
                                }
                            }
                        ]
                    }
                }
            ]
        },
    )

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return response

        def stream(self, *args, **kwargs):
            return _StreamResp(response)

    old = (runtime.settings, runtime.db)
    runtime.settings, runtime.db = settings, None
    try:
        with patch.object(ai_commands.httpx, "AsyncClient", return_value=FakeClient()), \
             patch.object(ai_commands, "_download_generated_image", fake_download):
            image, mime = asyncio.run(ai_commands._generate_image("a red square", "1:1"))
        assert image == _png()
        assert mime == "image/png"
    finally:
        runtime.settings, runtime.db = old
