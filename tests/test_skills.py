import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from bot.ai.skills import (
    SKILLS_DIR,
    clear_cache,
    load_skills,
    read_skill,
    search_skills,
    skill_index,
)
from bot.ai.tools import Toolbox, ToolContext


def _ctx(owner=True):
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
    )


def test_skills_load_from_the_prompt_directory():
    clear_cache()
    names = {skill.name for skill in load_skills()}
    assert {"github", "sandbox", "deploy", "media"} <= names
    for skill in load_skills():
        assert skill.path.startswith(str(SKILLS_DIR))
        assert skill.description
        assert skill.body
    assert {item["name"] for item in skill_index()} >= {"github", "sandbox"}


def test_search_prefers_the_matching_playbook():
    clear_cache()
    assert search_skills("open a pull request")[0].name in {"github", "sandbox"}
    assert search_skills("run tests in a sandbox")[0].name == "sandbox"
    assert search_skills("make a chart")[0].name == "media"
    assert search_skills("deploy to the vps")[0].name == "deploy"
    assert search_skills("zzzz nonsense") == []


def test_read_skill_is_path_safe_and_capped():
    clear_cache()
    skill = read_skill("GITHUB")
    assert skill is not None
    assert "confirm=true" in skill.body
    assert len(skill.body) <= 20_000
    assert read_skill("../etc/passwd") is None
    assert read_skill("not a name!") is None


def test_skill_tools_are_owner_only():
    async def main():
        box = Toolbox(MagicMock())
        guest = _ctx(owner=False)
        result = await box.execute("skill_search", {"query": "github"}, guest)
        assert "only the owner" in result

        owner = _ctx()
        found = json.loads(
            await box.execute("skill_search", {"query": "github"}, owner)
        )
        assert found[0]["name"] in {"github", "sandbox"}
        body = await box.execute("skill_read", {"name": found[0]["name"]}, owner)
        assert body.strip()

    asyncio.run(main())
