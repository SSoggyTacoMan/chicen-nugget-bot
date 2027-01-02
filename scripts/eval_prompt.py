#!/usr/bin/env python3
"""Run the persona golden cases against a real model.

    python scripts/eval_prompt.py                  # every case once
    python scripts/eval_prompt.py --runs 3 --only stop
    python scripts/eval_prompt.py --list           # no network, no credentials

Needs AI_API_KEY and AI_BASE_URL (the root .env is loaded). It never touches
Slack or data/bot.db: it renders the prompt, offers the same tool schemas the
speaker would get, makes one completion per case and checks the reply. Tools are
offered but never executed.

The cases are in tests/evals/persona_cases.json. Checks are deliberately blunt
(regexes and lengths), so read a failure before you believe it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES_PATH = ROOT / "tests" / "evals" / "persona_cases.json"

SERVICE_LINES = (
    "how can i help",
    "how can i assist",
    "great question",
    "happy to help",
    "certainly",
    "let me know if",
    "hope that helps",
    "i'm sorry, but",
    "as an ai",
    "want me to",
    "if you want i can",
    "if you'd like, i can",
    "here's the thing",
    "let's be honest",
    "you're absolutely right",
    "feel free to",
)
_CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_EMOJI_RE = re.compile(r":[0-9_+'-]*[a-z][a-z0-9_+'-]*:", re.IGNORECASE)
_URL_RE = re.compile(r"<?https?://\S+")


def voice_problems(text: str) -> list[str]:
    """House-style violations in one reply, ignoring code and links."""
    prose = _URL_RE.sub(" ", _CODE_RE.sub(" ", text or ""))
    lower = prose.lower().replace("’", "'")
    problems = [f"service line: {line!r}" for line in SERVICE_LINES if line in lower]
    if re.search(r"[—–]", prose):
        problems.append("dash")
    if ";" in re.sub(r"&(?:amp|lt|gt);", "", prose):
        problems.append("semicolon")
    if re.search(r"\[[^\]\n]+\]\(https?:", text or ""):
        problems.append("markdown link")
    if re.search(r"(?m)^#{1,6} ", prose):
        problems.append("markdown heading")
    if len(_EMOJI_RE.findall(prose)) > 2:
        problems.append("more than two emoji")
    if re.search(r"(?m)^\s*\*[a-z][^*\n]*s\b[^*\n]*\*\s*$", prose):
        problems.append("stage direction")
    return problems


# Words that date the speaker. Fine to echo when someone else says them first.
DATED_SLANG = ("bussin", "no cap", "skibidi", "rizz", "sigma", "slay", "yeet", "on fleek", "poggers", "gyatt")


def casual_problems(text: str, said: str = "") -> list[str]:
    """Ways a small-talk reply reads as written instead of typed."""
    prose = _URL_RE.sub(" ", _CODE_RE.sub(" ", text or "")).strip()
    problems = []
    if re.search(r"(?<!\.)\.(?=\s*(?:\n|$))", prose):
        problems.append("line ends in a period")
    if len(re.findall(r"(?<!\.)\.\s+(?=\S)", prose)) > 1:
        problems.append("row of full-stop sentences")
    if re.search(r",\s+(?:so |but |and )?(?:what|whats|what's|whatd|who|whos|which|where|how|hows|when)\b", prose, re.I):
        problems.append("question tacked onto a reaction")
    if len([line for line in prose.splitlines() if line.strip()]) > 1:
        problems.append("more than one line")
    for word in DATED_SLANG:
        pattern = rf"\b{re.escape(word)}\b"
        if re.search(pattern, prose, re.I) and not re.search(pattern, said, re.I):
            problems.append(f"dated slang: {word!r}")
    return problems


def sentences(text: str) -> int:
    clean = _CODE_RE.sub("code", text or "")
    return len([part for part in re.split(r"(?<![.!?])[.!?]+\s+|\n+", clean) if part.strip()])


def check_case(case: dict[str, Any], reply: str, calls: list[str]) -> list[str]:
    """Everything wrong with one reply; empty means it passed."""
    from bot.ai.agent import NO_REPLY, normalize_no_reply, reaction_names, split_reaction, workspace_emoji_palette

    allowed = reaction_names(workspace_emoji_palette("T0266FRGM"))
    text, reaction = split_reaction(reply, allowed)
    if "[react" in reply.lower() and not reaction:
        return [f"reacted with an emoji that isn't on the list: {reply[-60:]!r}"]
    # A reaction on its own is a reply, so it also breaks a silence.
    spoken = normalize_no_reply(text)
    text = spoken or (f":{reaction}:" if reaction else "")
    if case.get("words") and not spoken:
        return [
            "only reacted to something that needed words"
            if reaction
            else f"said nothing to something that needed words, called {calls or 'nothing'}"
        ]
    silent = text == NO_REPLY
    if case.get("no_reply"):
        return [] if silent and not calls else [f"should have stayed quiet, said {text[:80]!r}"]
    problems: list[str] = []
    wanted = case.get("calls") or []
    if wanted:
        if not set(wanted) & set(calls):
            problems.append(f"expected one of {wanted}, called {calls or 'nothing'}")
        return problems
    if silent:
        return ["stayed quiet when it was asked"]
    if case.get("no_calls") and calls:
        problems.append(f"called {calls}")
    if not text and not calls:
        problems.append("empty reply")
    if calls and not text:
        # Nothing runs the tool here, so words the case needs never arrive.
        return problems + (["called a tool instead of answering"] if case.get("must") else [])
    for pattern in case.get("must") or []:
        if not re.search(pattern, text, re.IGNORECASE):
            problems.append(f"missing /{pattern}/")
    if case.get("casual"):
        problems += casual_problems(text, case["text"])
    for pattern in case.get("must_not") or []:
        if re.search(pattern, text, re.IGNORECASE | re.MULTILINE):
            problems.append(f"matched /{pattern}/")
    if (limit := case.get("max_sentences")) and sentences(text) > limit:
        problems.append(f"{sentences(text)} sentences, limit {limit}")
    if (limit := case.get("max_chars")) and len(text) > limit:
        problems.append(f"{len(text)} chars, limit {limit}")
    return problems + voice_problems(text)


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def prompt_values(case: dict[str, Any]) -> dict[str, str]:
    """Neutral values for every placeholder, with the speaker's role applied."""
    from bot.ai.agent import TRIGGER_TEXT, workspace_emoji_palette

    owner = case.get("role") == "owner"
    dm = case.get("trigger") == "dm"
    values = {
        "bot_name": "chicen nugget",
        "assistant_name": "chicen nugget boi",
        "bot_user_id": "U0NUGGET",
        "assistant_user_id": "unknown",
        "active_identity": "chicen nugget (workspace bot app)",
        "active_identity_name": "chicen nugget",
        "active_identity_user_id": "U0NUGGET",
        "owner_id": "U0OWNER",
        "user_id": "U0OWNER" if owner else "U0GUEST",
        "is_owner": "yes" if owner else "no",
        "is_admin": "yes" if owner else "no",
        "is_moderator": "no",
        "location": "a direct message" if dm else "the channel #lounge (<#C0LOUNGE>)",
        "now": "Saturday 14 November 2026, 15:20 UTC",
        "trigger": TRIGGER_TEXT[case["trigger"]],
        "jev": "no extra classification",
        "memory": "none stored yet" if owner else "none",
        "integrations": "- Google Workspace: connected (owner only)\n- GitHub: public reads only",
        "quota": "hack club ai is available. no fallback is in use.",
        "repo_url": "https://github.com/SSoggyTacoMan/chicen-nugget-bot",
        "workspace_emoji": workspace_emoji_palette("T0266FRGM"),
    }
    for name in (
        "ai_model", "ai_fallback_model", "ai_assistant_model",
        "ai_assistant_fast_model", "ai_assistant_fallback_model", "ai_code_model",
        "ai_code_fallback_model", "imagine_model", "tts_model", "gate_model",
    ):
        values[name] = "example/model"
    return {f"{{{key}}}": value for key, value in values.items()}


def build_messages(case: dict[str, Any]) -> list[dict[str, str]]:
    """The messages production would send: prompt, turn note, history, message."""
    from bot.ai.agent import (
        OPS_PATH,
        PROMPT_PATH,
        TURN_NOTE,
        TURN_NOTE_POINTER,
        VOLATILE_KEYS,
        include_ops_manual,
        render_prompt,
    )

    owner = case.get("role") == "owner"
    dm = case.get("trigger") == "dm"
    template = PROMPT_PATH.read_text(encoding="utf-8")
    if include_ops_manual(
        is_owner=owner, is_admin=owner, secret=False, is_dm=dm, trigger=case["trigger"]
    ):
        template = f"{template.rstrip()}\n\n{OPS_PATH.read_text(encoding='utf-8')}"
    text = case["text"]
    if case.get("context"):
        text = (
            "[recent channel context, for reference]\n"
            f"{case['context']}\n[end context]\n\n[latest message]\n{text}"
        )
    # Earlier [said, replied] turns. A voice that holds for one message can still
    # drift into paragraphs once it is a few replies into a conversation.
    history = [
        {"role": role, "content": content}
        for turn in case.get("history") or []
        for role, content in zip(("user", "assistant"), turn, strict=True)
    ]
    values = prompt_values(case)
    stable = {**values, **dict.fromkeys(VOLATILE_KEYS, TURN_NOTE_POINTER)}
    return [
        {"role": "system", "content": render_prompt(template, stable)},
        {"role": "system", "content": render_prompt(TURN_NOTE, values)},
        *history,
        {"role": "user", "content": text},
    ]


async def run_case(client: Any, model: str, toolbox: Any, case: dict[str, Any]) -> tuple[str, list[str]]:
    response = await client.chat.completions.create(
        model=model,
        messages=build_messages(case),
        tools=toolbox.definitions_for(is_owner=case.get("role") == "owner"),
        tool_choice="auto",
        temperature=0.7,
        max_tokens=1500,
    )
    message = response.choices[0].message
    calls = [call.function.name for call in (message.tool_calls or [])]
    return (message.content or "").strip(), calls


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", help="defaults to AI_MODEL")
    parser.add_argument("--runs", type=int, default=1, help="repeat each case")
    parser.add_argument("--only", default="", help="substring of the case id")
    parser.add_argument("--min-pass", type=float, default=0.85)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()

    cases = [case for case in load_cases() if args.only in case["id"]]
    if args.list or not cases:
        print("\n".join(f"{c['id']:34} {c['role']:6} {c['trigger']:16} {c['text'][:60]}" for c in cases) or "no matching cases")
        return 0 if cases else 2

    from bot.ai.llm import make_chat_client
    from bot.ai.tools import Toolbox
    from bot.config import settings

    if not settings.ai_enabled:
        print("AI_API_KEY is not set, so there is nothing to evaluate against. try --list.")
        return 2
    client = make_chat_client(
        provider=settings.ai_provider,
        base_url=settings.ai_base_url,
        api_key=settings.ai_api_key,
        timeout=90.0,
        max_retries=2,
    )
    toolbox = Toolbox(settings)
    model = args.model or settings.ai_model
    passed = total = 0
    for case in cases:
        for _ in range(max(1, args.runs)):
            total += 1
            try:
                reply, calls = await run_case(client, model, toolbox, case)
                problems = check_case(case, reply, calls)
            except Exception as exc:  # noqa: BLE001 - one failed call is one failed case
                reply, calls, problems = "", [], [f"request failed: {type(exc).__name__}"]
            passed += not problems
            print(f"{'ok  ' if not problems else 'FAIL'} {case['id']}")
            if problems:
                print(f"     {'; '.join(problems)}\n     said: {reply[:300]!r} calls: {calls}")
    print(f"\n{passed}/{total} passed on {model}")
    return 0 if passed / total >= args.min_pass else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
