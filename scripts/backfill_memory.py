"""Embed stored conversation turns for semantic memory.

Run once after enabling AI_EMBEDDING_MODEL, then occasionally if you want to
catch up old history:

    .venv/bin/python scripts/backfill_memory.py 1000
"""

from __future__ import annotations

import asyncio
import sys

from bot.ai.memory import MemoryIndex
from bot.config import settings
from bot.db import Database


async def main() -> None:
    index = MemoryIndex(settings)
    if not index.enabled:
        print(
            "semantic memory is disabled: set AI_EMBEDDING_MODEL and, if the main "
            "provider is not OpenAI-compatible, AI_EMBEDDING_BASE_URL"
        )
        return
    db = Database(settings.db_path)
    db.init()
    try:
        limit = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    except ValueError:
        limit = 500
    # clamp: embedding the whole database in one run would blow the budget
    limit = max(1, min(limit, 10_000))
    indexed = await index.backfill(db, limit=limit)
    print(f"indexed {indexed} turn(s) with {index.model}")


if __name__ == "__main__":
    asyncio.run(main())
