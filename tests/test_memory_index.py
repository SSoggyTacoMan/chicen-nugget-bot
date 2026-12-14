"""Unit tests for MemoryIndex embed/remember/search/backfill."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from bot.ai.memory import MIN_EMBED_CHARS, MemoryIndex
from bot.db import Database


def _settings(**overrides):
    settings = MagicMock()
    settings.ai_embedding_model = "embed-model"
    settings.ai_embedding_api_key = "embed-key"
    settings.ai_embedding_base_url = ""
    settings.ai_api_key = "main-key"
    settings.ai_base_url = "https://example.test/v1"
    settings.ai_provider = "openai"
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


class FakeEmbeddings:
    def __init__(self, vectors=None, fail=False):
        self.calls = []
        self._vectors = vectors
        self._fail = fail

    async def create(self, model, input):
        self.calls.append((model, input))
        if self._fail:
            raise RuntimeError("embedding endpoint down")
        texts = input if isinstance(input, list) else [input]
        data = []
        for index, text in enumerate(texts):
            vector = (
                self._vectors(text)
                if callable(self._vectors)
                else (self._vectors or [1.0, 0.0])
            )
            item = MagicMock()
            item.index = index
            item.embedding = vector
            data.append(item)
        response = MagicMock()
        response.data = data
        return response


def _index(tmp_path, embeddings, **overrides):
    llm = MagicMock()
    llm.embeddings = embeddings
    return MemoryIndex(_settings(**overrides), llm, auto_client=False)


def test_disabled_without_model_or_key(tmp_path):
    mem = MemoryIndex(_settings(ai_embedding_model=""), auto_client=False)
    assert mem.enabled is False
    assert asyncio.run(mem.embed("hello there")) is None

    mem = MemoryIndex(_settings(ai_embedding_api_key="", ai_api_key=""), auto_client=False)
    assert mem.enabled is False


def test_embed_truncates_and_handles_failures(tmp_path):
    embeddings = FakeEmbeddings()
    mem = _index(tmp_path, embeddings)
    assert mem.enabled is True
    vector = asyncio.run(mem.embed("  hello world  "))
    assert vector == [1.0, 0.0]
    # input is stripped and capped at 8000 chars
    long_text = "x" * 9000
    asyncio.run(mem.embed(long_text))
    assert len(embeddings.calls[-1][1]) == 8000
    assert asyncio.run(mem.embed("   ")) is None

    failing = _index(tmp_path, FakeEmbeddings(fail=True))
    assert asyncio.run(failing.embed("hello world")) is None

    empty = FakeEmbeddings(vectors=lambda text: [])
    empty_llm = MagicMock()
    empty_resp = MagicMock()
    empty_resp.data = []
    empty_llm.embeddings.create = lambda model, input: _async_value(empty_resp)
    mem = MemoryIndex(_settings(), empty_llm, auto_client=False)
    assert asyncio.run(mem.embed("hello world")) is None


async def _async_value(value):
    return value


def test_remember_skips_short_text_and_stores_vectors(tmp_path):
    db = Database(str(tmp_path / "m.db"))
    db.init()
    embeddings = FakeEmbeddings(vectors=lambda text: [1.0, 0.0])
    mem = _index(tmp_path, embeddings)

    async def run():
        short_id = db.add_message("c1", "user", "U1", "ok")
        await mem.remember(db, message_id=short_id, conversation="c1", role="user", user_id="U1", text="ok")
        assert db.count_memory_vectors(mem.model) == 0  # below MIN_EMBED_CHARS

        long_id = db.add_message("c1", "assistant", "U1", "a much longer answer worth embedding")
        await mem.remember(db, message_id=long_id, conversation="c1", role="assistant", user_id="U1", text="a much longer answer worth embedding")
        assert db.count_memory_vectors(mem.model) == 1

        # no message_id -> no-op; disabled -> no-op
        await mem.remember(db, message_id=0, conversation="c1", role="user", user_id="U1", text="x" * 50)
        disabled = MemoryIndex(_settings(ai_embedding_model=""), auto_client=False)
        await disabled.remember(db, message_id=long_id, conversation="c1", role="user", user_id="U1", text="x" * 50)
        assert db.count_memory_vectors(mem.model) == 1

    asyncio.run(run())
    assert MIN_EMBED_CHARS == 8


def test_search_ranks_stored_vectors(tmp_path):
    db = Database(str(tmp_path / "m.db"))
    db.init()
    embeddings = FakeEmbeddings(vectors=lambda text: [1.0, 0.0] if "coffee" in text else [0.0, 1.0])
    mem = _index(tmp_path, embeddings)

    async def run():
        for text in ("i love iced coffee", "unrelated thing about cars"):
            mid = db.add_message("c1", "user", "U1", text)
            await mem.remember(db, message_id=mid, conversation="c1", role="user", user_id="U1", text=text)
        results = await mem.search(db, "coffee preferences")
        assert results
        assert results[0]["text"] == "i love iced coffee"
        assert results[0]["score"] > results[-1]["score"]
        # embed failure -> empty search instead of a crash
        failing = _index(tmp_path, FakeEmbeddings(fail=True))
        assert await failing.search(db, "anything") == []

    asyncio.run(run())


def test_embed_many_preserves_order_and_survives_batch_failure(tmp_path):
    embeddings = FakeEmbeddings(vectors=lambda text: [float(len(text)), 1.0])
    mem = _index(tmp_path, embeddings)
    vectors = asyncio.run(mem.embed_many(["aa", "bbbb", "c"], batch_size=2, concurrency=2))
    assert len(vectors) == 3
    assert vectors[0] == [2.0, 1.0]
    assert vectors[1] == [4.0, 1.0]
    assert vectors[2] == [1.0, 1.0]

    failing = _index(tmp_path, FakeEmbeddings(fail=True))
    assert asyncio.run(failing.embed_many(["a" * 10, "b" * 10])) == [None, None]
    assert asyncio.run(mem.embed_many([])) == []


def test_backfill_indexes_only_rows_without_vectors(tmp_path):
    db = Database(str(tmp_path / "m.db"))
    db.init()
    embeddings = FakeEmbeddings(vectors=lambda text: [1.0, 0.0])
    mem = _index(tmp_path, embeddings)

    async def run():
        ids = [
            db.add_message("c1", "user", "U1", "first message worth embedding"),
            db.add_message("c1", "assistant", "U1", "second message worth embedding"),
        ]
        assert await mem.backfill(db, limit=10) == 2
        assert db.count_memory_vectors(mem.model) == 2
        # already indexed -> nothing new
        assert await mem.backfill(db, limit=10) == 0

    asyncio.run(run())

    disabled = MemoryIndex(_settings(ai_embedding_model=""), auto_client=False)
    assert asyncio.run(disabled.backfill(db)) == 0
