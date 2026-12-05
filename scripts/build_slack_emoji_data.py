"""Regenerate the Slack standard-emoji name map used by ``bot/emoji_export.py``.

Slack's standard emoji names are not exposed by ``emoji.list`` (it only returns
workspace customs). The names and their Unicode codepoints come from
``iamcal/emoji-data`` (MIT), the same table Slack's own emoji picker is based on.

    .venv/bin/python scripts/build_slack_emoji_data.py
"""

from __future__ import annotations

import json
import urllib.request
from datetime import date
from pathlib import Path

SOURCE = "https://raw.githubusercontent.com/iamcal/emoji-data/master/emoji.json"
OUTPUT = Path(__file__).resolve().parents[1] / "bot" / "slack_emoji_data.json"
LICENSE = """This file covers bot/slack_emoji_data.json, generated from iamcal/emoji-data.

The MIT License (MIT)

Copyright (c) 2013 Cal Henderson

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def main() -> None:
    with urllib.request.urlopen(SOURCE, timeout=30) as response:
        emoji_data = json.load(response)

    names: dict[str, str] = {}
    for emoji in emoji_data:
        unified = str(emoji.get("unified") or "").strip()
        if not unified:
            continue
        ordered: list[str] = []
        canonical = str(emoji.get("short_name") or "").strip()
        if canonical:
            ordered.append(canonical)
        for name in emoji.get("short_names") or []:
            value = str(name or "").strip()
            if value and value not in ordered:
                ordered.append(value)
        # Canonical names are inserted first so the reverse lookup in
        # emoji_export.py prefers a readable display name for raw unicode
        # requests ("export 🤫" becomes shushing_face, not an alias).
        for name in ordered:
            names.setdefault(name, unified)

    payload = {
        "_source": "iamcal/emoji-data (MIT) https://github.com/iamcal/emoji-data",
        "_generated": date.today().isoformat(),
        "names": names,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    OUTPUT.with_suffix(".LICENSE").write_text(LICENSE, encoding="utf-8")
    print(f"wrote {len(names)} names to {OUTPUT}")


if __name__ == "__main__":
    main()
