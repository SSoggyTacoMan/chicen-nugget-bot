from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from bot.db import Database
from bot.features import access
from bot.runtime import runtime


def test_deny_modal_does_not_trust_private_metadata_for_the_actor(tmp_path):
    db = Database(str(tmp_path / "access.db"))
    db.init()
    request_id = db.create_access_request("U_REQUESTER", "let me in")

    old_db, old_settings = runtime.db, runtime.settings
    runtime.db = db
    runtime.settings = MagicMock()
    runtime.settings.can_moderate.side_effect = lambda user: user == "U_ADMIN"
    runtime.settings.logs_channel_id = None
    view = {
        "private_metadata": json.dumps(
            {
                "admin": "U_ADMIN",
                "id": request_id,
                "channel": "C_ADMIN",
                "ts": "1.1",
            }
        ),
        "state": {},
    }
    body = {"user": {"id": "U_GUEST"}}

    try:
        asyncio.run(
            access.on_deny_submit(
                AsyncMock(), body, view, AsyncMock()
            )
        )
    finally:
        runtime.db, runtime.settings = old_db, old_settings
        db.close()

    # A forged/foreign metadata admin cannot make a normal member act.
    assert db.access_request(request_id)["status"] == "pending"
