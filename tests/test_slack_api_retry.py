import asyncio
from unittest.mock import AsyncMock, patch

from bot.slack_api import all_channels


def test_all_channels_retries_slack_rate_limits():
    class Client:
        def __init__(self):
            self.calls = 0

        async def conversations_list(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("ratelimited")
            return {"channels": [{"id": "C1", "name": "general"}]}

    client = Client()

    async def run():
        with patch("bot.slack_api.asyncio.sleep", AsyncMock()):
            return await all_channels(client)

    channels = asyncio.run(run())
    assert [channel["id"] for channel in channels] == ["C1"]
    assert client.calls == 2


def test_all_users_retries_slack_rate_limits():
    from bot.slack_api import all_users

    class Client:
        def __init__(self):
            self.calls = 0

        async def users_list(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("ratelimited")
            return {"members": [{"id": "U1", "name": "alice"}]}

    client = Client()

    async def run():
        with patch("bot.slack_api.asyncio.sleep", AsyncMock()):
            return await all_users(client)

    users = asyncio.run(run())
    assert [user["id"] for user in users] == ["U1"]
    assert client.calls == 2


def test_post_splits_oversized_plain_text():
    from bot.slack_api import post
    from bot.utils.text import MAX_SLACK_TEXT

    calls = []

    class Resp:
        def __init__(self, data):
            self.data = data

    class Client:
        async def chat_postMessage(self, **kwargs):
            calls.append(kwargs)
            return Resp({"ok": True, "ts": f"{len(calls)}.0", "message": {}})

    big = "word " * 2000  # ~10k chars, over the limit
    assert len(big) > MAX_SLACK_TEXT

    async def run():
        return await post(Client(), "C1", big)

    result = asyncio.run(run())
    assert result == {"ok": True, "ts": f"{len(calls)}.0", "message": {}}
    assert len(calls) > 1
    assert all(len(c["text"]) <= MAX_SLACK_TEXT for c in calls)
    assert all(c["blocks"] is None for c in calls)
    # numbered parts, and the content survives the split
    assert calls[0]["text"].startswith("(1/")
    body = " ".join(" ".join(c["text"].split()[1:]) for c in calls)
    assert body.split() == big.split()


def test_post_ephemeral_splits_oversized_text():
    from bot.slack_api import post_ephemeral
    from bot.utils.text import MAX_SLACK_TEXT

    calls = []

    class Client:
        async def chat_postEphemeral(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True}

    async def run():
        big = "x" * (MAX_SLACK_TEXT * 3 + 100)
        assert await post_ephemeral(Client(), "C1", "U1", big) is True

    asyncio.run(run())
    assert len(calls) >= 3
    assert all(len(c["text"]) <= MAX_SLACK_TEXT for c in calls)
    assert calls[0]["text"].startswith("(1/")


def test_post_keeps_blocks_and_short_text_single():
    from bot.slack_api import post

    calls = []

    class Resp:
        def __init__(self, data):
            self.data = data

    class Client:
        async def chat_postMessage(self, **kwargs):
            calls.append(kwargs)
            return Resp({"ok": True, "ts": "1.0"})

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]

    async def run():
        await post(Client(), "C1", "short", blocks=blocks)
        await post(Client(), "C1", "y" * (MAX_SLACK_TEXT + 5), blocks=blocks)

    from bot.utils.text import MAX_SLACK_TEXT  # noqa: F401  (used above)
    asyncio.run(run())
    assert len(calls) == 2  # blocks posts are never split
    assert calls[0]["blocks"] == blocks


def test_update_clamps_fallback_text_when_blocks_present():
    from bot.slack_api import update
    from bot.utils.text import MAX_SLACK_TEXT

    calls = []

    class Client:
        async def chat_update(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True}

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "real body"}}]

    async def run():
        ok = await update(Client(), "C1", "1.0", "y" * (MAX_SLACK_TEXT + 500), blocks=blocks)
        assert ok is True
        ok = await update(Client(), "C1", "1.0", "short")
        assert ok is True

    asyncio.run(run())
    assert len(calls[0]["text"]) == MAX_SLACK_TEXT
    assert calls[0]["blocks"] == blocks
    assert calls[1]["text"] == "short"


def test_post_notification_text_splits_block_body_under_block_cap():
    from bot.slack_api import post

    calls = []

    class Resp:
        def __init__(self, data):
            self.data = data

    class Client:
        async def chat_postMessage(self, **kwargs):
            calls.append(kwargs)
            return Resp({"ok": True, "ts": "1.0"})

    async def run():
        # text over the plain-text limit but under it per chunk: the chunking
        # path fires first, so use a size between the block cap and the text cap
        body = "word " * 700  # ~3500 chars: one plain-text chunk, over 3000 block cap
        await post(Client(), "C1", body, notification_text="secret reply")

    asyncio.run(run())
    assert len(calls) == 1
    assert calls[0]["text"] == "secret reply"
    blocks = calls[0]["blocks"]
    assert len(blocks) == 2
    assert all(len(b["text"]["text"]) <= 3000 for b in blocks)
    joined = " ".join(b["text"]["text"] for b in blocks)
    assert "word" in joined
