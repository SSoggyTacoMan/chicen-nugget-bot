import json
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "slack-app-manifest.json"


def test_manifest_enables_the_surfaces_the_code_uses():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    bot_scopes = set(data["oauth_config"]["scopes"]["bot"])
    events = set(data["settings"]["event_subscriptions"]["bot_events"])

    assert "chat:write" in bot_scopes
    assert {"canvases:read", "canvases:write"} <= bot_scopes
    assert {"bookmarks:read", "bookmarks:write"} <= bot_scopes
    assert {"app_home_opened", "reaction_removed"} <= events
    assert data["features"]["app_home"]["home_tab_enabled"] is True
    assert {"nugget_explain", "nugget_summarize"} <= {
        item["callback_id"] for item in data["features"]["shortcuts"]
    }
