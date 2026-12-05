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
