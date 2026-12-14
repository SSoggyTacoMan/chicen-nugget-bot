"""On-demand playbooks in ``prompts/skills``.

Long procedures do not belong in the always-loaded persona. A skill is a small
markdown file with front matter; the model searches the index, reads one body,
and then acts. Reading is path-safe and capped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parents[2] / "prompts" / "skills"
MAX_SKILL_CHARS = 20_000
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how",
    "i", "in", "is", "it", "of", "on", "or", "that", "the", "this", "to",
    "use", "what", "when", "where", "with", "you",
}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    path: str


def _parse(text: str, path: Path) -> Skill | None:
    raw = text.strip()
    name = ""
    description = ""
    body = raw
    if raw.startswith("---"):
        parts = raw.split("\n---", 1)
        if len(parts) == 2:
            header = parts[0].lstrip("-").strip()
            body = parts[1].lstrip()
            for line in header.splitlines():
                key, _, value = line.partition(":")
                key = key.strip().lower()
                value = value.strip()
                if key == "name":
                    name = value
                elif key == "description":
                    description = value
    name = (name or path.stem).strip().lower()
    if not _NAME.match(name):
        return None
    if not description:
        description = body.splitlines()[0].lstrip("# ").strip() if body else name
    return Skill(
        name=name,
        description=description[:400],
        body=body.strip()[:MAX_SKILL_CHARS],
        path=str(path),
    )


@lru_cache(maxsize=1)
def load_skills() -> tuple[Skill, ...]:
    if not SKILLS_DIR.exists():
        return ()
    skills: list[Skill] = []
    for path in sorted(SKILLS_DIR.glob("*.md")):
        try:
            parsed = _parse(path.read_text(encoding="utf-8"), path)
        except OSError:
            continue
        if parsed is not None:
            skills.append(parsed)
    return tuple(skills)


def clear_cache() -> None:
    load_skills.cache_clear()
    _skill_words.cache_clear()


def skill_index() -> list[dict[str, str]]:
    return [
        {"name": skill.name, "description": skill.description}
        for skill in load_skills()
    ]


@lru_cache(maxsize=64)
def _skill_words(skill: Skill) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Token sets for a skill, computed once (skills are immutable)."""
    name = frozenset(_WORD.findall(skill.name.replace("-", " ")))
    description = frozenset(_WORD.findall(skill.description.lower()))
    body = frozenset(_WORD.findall(skill.body.lower()))
    return name, description, body


def _score(query: str, skill: Skill) -> int:
    words = {word for word in _WORD.findall(query.lower()) if word not in _STOP}
    if not words:
        return 0
    name, description, body = _skill_words(skill)
    return (
        10 * len(words & name)
        + 5 * len(words & description)
        + len(words & body)
    )


def search_skills(query: str, limit: int = 3) -> list[Skill]:
    ranked = sorted(
        ((_score(query, skill), skill) for skill in load_skills()),
        key=lambda item: item[0],
        reverse=True,
    )
    return [skill for score, skill in ranked if score > 0][: max(1, min(10, limit))]


def read_skill(name: str) -> Skill | None:
    if not _NAME.match((name or "").strip().lower()):
        return None
    wanted = name.strip().lower()
    for skill in load_skills():
        if skill.name == wanted:
            return skill
    return None


__all__ = [
    "MAX_SKILL_CHARS",
    "SKILLS_DIR",
    "Skill",
    "clear_cache",
    "load_skills",
    "read_skill",
    "search_skills",
    "skill_index",
]
