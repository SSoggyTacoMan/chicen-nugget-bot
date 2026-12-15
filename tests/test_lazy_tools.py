import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from bot.ai.tools import Toolbox, ToolContext


def _ctx(owner=True, secret=False):
    return ToolContext(
        db=MagicMock(),
        settings=MagicMock(),
        client=AsyncMock(),
        user_client=None,
        bot_user_id="U_BOT",
        user_id="U1",
        channel_id="C1",
        thread_ts=None,
        is_dm=True,
        is_owner=owner,
        is_admin=owner,
        ephemeral=secret,
    )


def test_lazy_tools_cut_the_always_on_surface():
    box = Toolbox(MagicMock())
    core = box.definitions_for(is_owner=True)
    core_names = {item["function"]["name"] for item in core}
    assert "find_tools" in core_names
    assert "search_slack" in core_names
    assert "sandbox" not in core_names
    assert "github_write" not in core_names
    assert len(core) < len(box.definitions)
    assert len(core) <= 40
    assert len(json.dumps(core)) < len(json.dumps(box.definitions)) * 0.6


def test_loading_a_deferred_tool_makes_it_visible():
    box = Toolbox(MagicMock())
    loaded = frozenset({"sandbox"})
    names = {
        item["function"]["name"]
        for item in box.definitions_for(is_owner=True, loaded_tools=loaded)
    }
    assert "sandbox" in names
    assert "find_tools" in names
    assert "github_write" not in names


def test_guest_and_secret_surfaces_do_not_gain_find_tools():
    box = Toolbox(MagicMock())
    guest = {
        item["function"]["name"]
        for item in box.definitions_for(is_owner=False)
    }
    assert "find_tools" not in guest
    assert "get_weather" in guest
    assert "sandbox" not in guest
    secret = {
        item["function"]["name"]
        for item in box.definitions_for(is_owner=False, ephemeral=True)
    }
    assert secret == {"search_web", "fetch_url", "get_weather", "roll_dice", "nugget_fact", "magic_8ball"}


def test_find_tools_loads_matches_and_schemas():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute("find_tools", {"query": "merge a pull request"}, ctx)
        )
        assert result["loaded"] == ["github_write"]
        assert result["tools"][0]["name"] == "github_write"
        assert "parameters" in result["tools"][0]
        assert "github_write" in ctx.loaded_tools
        visible = {
            item["function"]["name"]
            for item in box.definitions_for(
                is_owner=True, loaded_tools=frozenset(ctx.loaded_tools)
            )
        }
        assert "github_write" in visible

    asyncio.run(main())


def test_find_tools_finds_avatar_by_pfp():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(await box.execute("find_tools", {"query": "pfp"}, ctx))
        assert result["loaded"] == [
            "fetch_user_avatar",
            "generate_image",
            "overlay_image",
        ]
        assert "fetch_user_avatar" in ctx.loaded_tools
        assert "generate_image" in ctx.loaded_tools
        assert "overlay_image" in ctx.loaded_tools

    asyncio.run(main())


def test_find_tools_finds_image_editing():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute("find_tools", {"query": "edit my pfp"}, ctx)
        )
        assert "generate_image" in result["loaded"]
        assert "generate_image" in ctx.loaded_tools

    asyncio.run(main())


def test_find_tools_finds_local_image_overlay():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute("find_tools", {"query": "overlay a sticker"}, ctx)
        )
        assert result["loaded"] == ["overlay_image"]
        assert "overlay_image" in ctx.loaded_tools

    asyncio.run(main())


def test_find_tools_finds_overlay_for_emoji_on_pfp():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute(
                "find_tools", {"query": "add an emoji to my pfp"}, ctx
            )
        )
        assert "overlay_image" in result["loaded"]
        assert "overlay_image" in ctx.loaded_tools

    asyncio.run(main())


def test_find_tools_miss_lists_deferred_names_and_loads_nothing():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute("find_tools", {"query": "zzzz nonsense"}, ctx)
        )
        assert result["loaded"] == []
        assert "sandbox" in result["deferred"]
        assert ctx.loaded_tools == set()

    asyncio.run(main())


def test_find_tools_is_owner_only():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx(owner=False)
        result = await box.execute("find_tools", {"query": "sandbox"}, ctx)
        assert "only the owner" in result

    asyncio.run(main())


def test_find_tools_limit_is_bounded():
    async def main():
        box = Toolbox(MagicMock())
        ctx = _ctx()
        result = json.loads(
            await box.execute(
                "find_tools", {"query": "image chart deck", "limit": 99}, ctx
            )
        )
        assert len(result["loaded"]) <= 5

    asyncio.run(main())


def test_int_arg_clamps_and_survives_garbage():
    from bot.ai.tools import _int_arg

    assert _int_arg({"limit": "5"}, "limit", 3, 1, 10) == 5
    assert _int_arg({"limit": "999"}, "limit", 3, 1, 10) == 10
    assert _int_arg({"limit": "lots"}, "limit", 3, 1, 10) == 3
    assert _int_arg({}, "limit", 3, 1, 10) == 3
    assert _int_arg({"limit": None}, "limit", 3, 1, 10) == 3
    assert _int_arg({"limit": 7.9}, "limit", 3, 1, 10) == 7


def test_allowlists_only_name_defined_tools():
    box = Toolbox(MagicMock())
    defined = {item["function"]["name"] for item in box.definitions}
    for name in box.GUEST_TOOLS | box.SECRET_TOOLS | box.GUEST_EXTRA_TOOLS | box.DEFERRED_TOOLS:
        assert name in defined, name
    # every defined tool has a handler
    for name in defined:
        assert hasattr(box, f"_tool_{name}"), name
        assert callable(getattr(box, f"_tool_{name}")), name
