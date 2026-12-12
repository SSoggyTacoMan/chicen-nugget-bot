import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot import almanac, freedom, games, lastfm
from bot.db import Database
from bot.features import morning, sky, wrapup
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "extras.db"))
    db.init()
    return db


def test_lastfm_now_playing_and_top():
    async def main():
        settings = SimpleNamespace(lastfm_api_key="key", lastfm_user="user")
        old = runtime.settings
        runtime.settings = settings
        try:
            assert lastfm.configured() is True
            with patch.object(
                lastfm,
                "_get",
                AsyncMock(
                    return_value={
                        "recenttracks": {
                            "track": [
                                {
                                    "name": "Song",
                                    "artist": {"#text": "Artist"},
                                    "album": {"#text": "Album"},
                                    "@attr": {"nowplaying": "true"},
                                }
                            ]
                        }
                    }
                ),
            ):
                text = await lastfm.now_playing()
            assert "Song by Artist" in text
            with patch.object(
                lastfm,
                "_get",
                AsyncMock(
                    return_value={
                        "topartists": {
                            "artist": [{"name": "A", "playcount": "5"}]
                        }
                    }
                ),
            ):
                lines = await lastfm.top("artists")
            assert lines == ["A (5 plays)"]
        finally:
            runtime.settings = old

    asyncio.run(main())


def test_almanac_filters_and_events():
    async def main():
        with patch.object(
            almanac,
            "_get",
            AsyncMock(
                return_value={
                    "holidays": [
                        {"text": "Christian feast day"},
                        {"text": "Roald Dahl Day"},
                    ]
                }
            ),
        ):
            assert await almanac.fun_days_today() == ["Roald Dahl Day"]
        with patch.object(
            almanac,
            "_get",
            AsyncMock(return_value={"selected": [{"year": 1969, "text": "Moon landing"}]}),
        ):
            events = await almanac.on_this_day(7, 20)
        assert events[0]["year"] == "1969"

    asyncio.run(main())


def test_games_tic_tac_toe_win_and_connect4(tmp_path):
    async def main():
        db = _db(tmp_path)
        old = runtime.db
        runtime.db = db
        try:
            text = games.new_game("U1", "tictactoe")
            assert "your move" in text
            # Put X one move from a win, then play it.
            db.set_game(
                "U1",
                "tictactoe",
                '{"board": ["X", "X", " ", "O", "O", " ", " ", " ", " "], "done": false}',
            )
            won = games.move("U1", 3)
            assert "you win" in won
            assert "XXX" not in won  # rendered as a grid, not a row string

            games.new_game("U1", "connect4")
            moved = games.move("U1", 1)
            assert "i dropped in column" in moved
            assert "1 2 3 4 5 6 7" in moved
            assert games.quit_game("U1") == "game cleared."
        finally:
            runtime.db = old

    asyncio.run(main())


def test_freedom_only_targets_allowlisted_devices():
    settings = SimpleNamespace(
        freedom_api_base="https://freedom.example",
        freedom_api_key="key",
        freedom_device_names=frozenset({"phone", "laptop"}),
    )
    old = runtime.settings
    runtime.settings = settings
    try:
        assert freedom.configured() is True
        mine = {1: {"id": 1, "name": "phone"}, 2: {"id": 2, "name": "laptop"}}
        assert freedom.resolve_device_ids([], mine) == [1, 2]
        assert freedom.resolve_device_ids(["phone"], mine) == [1]
        assert isinstance(freedom.resolve_device_ids(["dad-phone"], mine), str)
        data = {
            "active": [
                {"id": 10, "device_ids": [1]},
                {"id": 11, "device_ids": [1, 99]},
            ]
        }
        assert [item["id"] for item in freedom.my_items(data, ("active",), {1, 2})] == [10]
    finally:
        runtime.settings = old


def test_wrapup_falls_back_to_facts():
    async def main():
        settings = SimpleNamespace(ai_enabled=False, owner_user_id="U1")
        old = (runtime.settings, runtime.agent)
        runtime.settings = settings
        runtime.agent = None
        try:
            with patch.object(wrapup, "_facts", AsyncMock(return_value=["slack messages today: 42"])):
                text = await wrapup.build_wrapup()
            assert "42" in text
        finally:
            runtime.settings, runtime.agent = old

    asyncio.run(main())


def test_wrapup_uses_the_model_when_available():
    async def main():
        settings = SimpleNamespace(ai_enabled=True, owner_user_id="U1")
        agent = SimpleNamespace(complete=AsyncMock(return_value="warm summary"))
        old = (runtime.settings, runtime.agent)
        runtime.settings, runtime.agent = settings, agent
        try:
            with patch.object(wrapup, "_facts", AsyncMock(return_value=["slack messages today: 42"])):
                text = await wrapup.build_wrapup()
            assert text == "warm summary"
            agent.complete.assert_awaited_once()
        finally:
            runtime.settings, runtime.agent = old

    asyncio.run(main())


def test_morning_builds_from_optional_pieces():
    async def main():
        settings = SimpleNamespace(ai_enabled=False, owner_user_id="U1")
        old = (runtime.settings, runtime.db)
        runtime.settings, runtime.db = settings, MagicMock()
        runtime.db.kv_get.return_value = None
        try:
            with patch.object(morning.almanac, "fun_days_today", AsyncMock(return_value=["Doughnut Day"])), \
                 patch.object(morning.almanac, "public_holidays_today", AsyncMock(return_value=[])), \
                 patch.object(morning.weather, "line", AsyncMock(return_value="clear 12°C")), \
                 patch.object(morning, "_news_line", AsyncMock(return_value="A headline")):
                text = await morning.build_morning()
            assert "Doughnut Day" in text
            assert "12°C" in text
        finally:
            runtime.settings, runtime.db = old

    asyncio.run(main())


def test_sky_skips_clouds_and_reports_aurora():
    async def main():
        with patch.object(sky.weather, "sunset_cloud", AsyncMock(return_value=("16:30", 90))):
            assert await sky.build_sky() is None
        with patch.object(sky.weather, "sunset_cloud", AsyncMock(return_value=("16:30", 20))), \
             patch.object(sky, "_kp", AsyncMock(return_value=7.0)), \
             patch.object(sky, "_meteor_today", return_value=None):
            text = await sky.build_sky()
        assert "Kp 7" in text
        assert "16:30" in text

    asyncio.run(main())


def test_journal_entries_are_day_attributed(tmp_path):
    db = _db(tmp_path)
    db.add_recap_entry(
        user_id="U1",
        day="2026-12-01",
        text="shipped a thing",
        kind="public",
        channel_id="C1",
        message_ts="1.1",
    )
    assert db.recap_entries("U1", day="2026-12-01")[0]["text"] == "shipped a thing"
    assert db.recap_entries("U1", since="2026-12-01")[0]["kind"] == "public"


def test_optional_tools_are_wired_and_private(tmp_path):
    async def main():
        from bot.ai.tools import Toolbox, ToolContext

        db = _db(tmp_path)
        old_db, old_settings = runtime.db, runtime.settings
        runtime.db = db
        runtime.settings = SimpleNamespace(
            owner_user_id="U_OWNER",
            lastfm_api_key=None,
            lastfm_user=None,
            freedom_api_base=None,
            freedom_api_key=None,
            freedom_device_names=frozenset(),
        )
        box = Toolbox(MagicMock(), db=db)
        owner = ToolContext(
            db=db,
            settings=MagicMock(),
            client=AsyncMock(),
            user_client=None,
            bot_user_id="U_BOT",
            user_id="U_OWNER",
            channel_id="D1",
            thread_ts=None,
            is_dm=True,
            is_owner=True,
            is_admin=True,
        )
        with patch.object(almanac, "on_this_day", AsyncMock(return_value=[{"year": "1969", "text": "Moon"}])):
            assert "Moon" in await box.execute("on_this_day", {}, owner)
        with patch.object(lastfm, "now_playing", AsyncMock(return_value="Song by Artist")):
            assert "Song by Artist" in await box.execute("now_playing", {}, owner)
        started = await box.execute(
            "play_game", {"action": "new", "game": "tictactoe"}, owner
        )
        assert "your move" in started
        moved = await box.execute("play_game", {"action": "move", "move": 5}, owner)
        assert "i placed O" in moved
        assert "freedom isn't configured" in await box.execute("freedom", {"action": "list_devices"}, owner)
        runtime.db, runtime.settings = old_db, old_settings

    asyncio.run(main())


def test_status_block_can_include_a_message_line(tmp_path):
    from bot.features import home

    db = _db(tmp_path)
    blocks = home._status_blocks(
        db,
        SimpleNamespace(
            bot_name="nugget",
            ai_enabled=True,
            ai_daily_budget_usd=5.0,
            ai_user_daily_budget_usd=1.0,
        ),
        "• today: *42*",
    )
    assert any(
        block.get("type") == "section"
        and any(
            "today: *42*" in str(field.get("text", ""))
            for field in block.get("fields") or []
        )
        for block in blocks
    )


def test_morning_escapes_external_facts(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from bot.features import morning
    from bot.runtime import runtime

    monkeypatch.setattr(morning.almanac, "fun_days_today", AsyncMock(return_value=["Nugget <!channel> Day"]))
    monkeypatch.setattr(morning.almanac, "public_holidays_today", AsyncMock(return_value=[]))
    monkeypatch.setattr(morning.weather, "line", AsyncMock(return_value=None))
    monkeypatch.setattr(morning, "_news_line", AsyncMock(return_value="<@U999> headline"))
    from types import SimpleNamespace
    monkeypatch.setattr(runtime, "settings", SimpleNamespace(ai_enabled=False, owner_user_id="U_OWNER"))
    text = asyncio.run(morning.build_morning())
    assert "<!channel>" not in text
    assert "&lt;!channel&gt;" in text
    assert "<@U999>" not in text


def test_lastfm_track_lines_escape_api_text():
    from bot.lastfm import _track_line, top

    line = _track_line(
        {
            "name": "Song <@U999>",
            "artist": {"#text": "Artist <!channel>"},
            "album": {"#text": "Album <https://evil.example|x>"},
        }
    )
    assert "<@U999>" not in line and "&lt;@U999&gt;" in line
    assert "<!channel>" not in line
    assert "<https://evil.example|x>" not in line
