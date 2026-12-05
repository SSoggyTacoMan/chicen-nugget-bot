# AGENTS.md

chicen nugget is a single-process Python Slack bot (Slack Bolt, socket mode) with two Slack identities: the workspace bot app and optional "boi", a user-account assistant on a separate websocket. They share one SQLite database and one tool registry; there is no HTTP server. `README.md` covers behavior, setup, environment variables, and deployment.

## Commands

- Use Python 3.11+ (CI uses 3.13). Setup:
  `python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.in`
  `requirements.txt` is runtime-only; pytest and ruff are in `requirements-dev.in`. CI, Docker, and deploy install the hash-pinned `requirements.lock` / `requirements-dev.lock` instead.
- `pytest` runs the suite and needs no Slack or AI credentials. `pyproject.toml` already adds `-q`; run plain `pytest` to keep the pass/fail summary. Single target: `pytest tests/test_features.py::test_shift_hhmm`.
- `python -m compileall -q bot main.py` is CI's syntax gate.
- `ruff check bot tests --select E9,F63,F7,F82` is the only lint CI enforces. Full `ruff check bot tests` currently reports many pre-existing style findings; do not treat it as a gate or mass-fix unrelated files.
- `python main.py` needs real `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `OWNER_USER_ID`, and `AI_API_KEY`. Importing `bot.config` does not validate them, so startup cannot be smoke-tested without credentials.
- When changing dependencies, regenerate the locks (the exact uv commands are in the lockfile headers):
  `uv pip compile requirements.txt --universal --python-version 3.11 --generate-hashes -o requirements.lock`
  `uv pip compile requirements-dev.in --universal --python-version 3.11 --generate-hashes -o requirements-dev.lock`

## Architecture and conventions

- Entry point: `main.py` → `bot/app.py:run()`; `bot/handlers.py` registers Slack events. `bot/features/` holds Slack-facing flows (agent events, slash commands, setup, scheduler, welcomer, access). `bot/ai/` holds the model loop, tool registry, sandbox, browser, memory, budget, the active-turn registry (`bot/ai/turns.py`), the read-only helper loops (`bot/ai/subagent.py`) and the approval-card gate (`bot/features/approvals.py`), the help-channel/FAQ flow (`bot/features/help.py`, `bot/slack_canvas.py`) and snippets (`bot/features/snippets.py`), channel anchors (`bot/features/anchors.py`), App Home (`bot/features/home.py`), MCP (`bot/features/mcp.py`, `bot/ai/mcp.py`), message stats (`bot/message_stats.py`) and opt-in streaming (`bot/slack_stream.py`). Normal chat replies are delivered by the bot app under Boi's name through `bot/boi_delivery.py`; `bot/identity.py` owns the Boi name/profile, and `bot/features/control.py` creates the owner-only private control channel. Optional personal extras live in `bot/message_stats.py`, `bot/almanac.py`, `bot/games.py`, `bot/lastfm.py`, `bot/weather.py`, `bot/freedom.py` and the `ai_tasks`/`compact`/`bans`/`weekly`/`news`/`hackatime_watch`/`morning`/`wrapup`/`sky`/`games` feature modules; they are off unless their config key or env credentials enable them. Long procedures live in `prompts/skills/` and load through `bot/ai/skills.py`. Long turns are cancellable with `/nugget stop`; one temporary status line is managed by `bot/features/progress.py`.
- `bot/runtime.py` is a process-global `runtime` (settings, DB, Slack clients, agent, budget, locks). Handlers use it directly instead of dependency injection. Tests that replace `runtime.settings` or `runtime.db` must save and restore it in `finally` (see `tests/test_features.py`), or state leaks between tests.
- `bot/config.py:settings` is a frozen dataclass built from env at import (root `.env` is auto-loaded). Required values are checked only by `settings.missing_required()` in `run()`. Many settings are overridden at runtime by SQLite `kv` keys named `config:<name>`; use `runtime.db.kv_get(...)` with a settings fallback. If an env edit seems ignored, check for a DB override first.
- Persistence is one SQLite file, usually `data/bot.db`. The schema is inline in `bot/db.py:SCHEMA`, and `Database.init()` contains manual `ALTER TABLE` shims for old databases. There is no migration framework: update `SCHEMA` and add an idempotent shim when existing databases need a column. Secret-looking `config:` kv values are Fernet-encrypted; write them through `kv_set`, never raw SQL.
- Tools are permission-gated. `Toolbox.GUEST_TOOLS` and `SECRET_TOOLS` are explicit allowlists, and `tests/test_security_hardening.py` asserts guests never see `sandbox`, `run_code`, `browser`, `github_write`, or `api_request`. `Toolbox.execute` refuses non-owner calls outside `GUEST_TOOLS | GUEST_EXTRA_TOOLS` even when the model names a tool it was never offered, so a new tool must be added to an allowlist before a guest can reach it. Adding or exposing a tool means updating the schema, implementation, `definitions_for`/allowlists, prompt docs, and tests.
- Prompts are behavior. `prompts/system.md` is always loaded; `prompts/ops.md` is the detailed manual only for owner/admin DMs and explicit reaction/shortcut turns (`include_ops_manual`). `tests/test_prompt.py` validates placeholders and core content. Editing either changes the persona digest and clears stored chat history once on the next start; ship the two files together.
- The bot is single-tenant: one owner, one database, one sandbox root. `ADMIN_USER_IDS` are trusted co-operators, not owners; `ADMIN_PRIVATE_ACCESS` makes them owner-equivalent. Use `scripts/new-instance.sh` for another person, not another admin.
- `runtime.client` is the bot app, `runtime.user_client` is boi, and `runtime.owner_client` is the owner's native token. Don't interchange them.
- Tests are plain pytest, not pytest-asyncio; drive async code with `asyncio.run(...)`. Use `tmp_path` and `Database(str(tmp_path / ...))`, never the real `data/bot.db`.

## Deploy

- Pushing to `main` runs `.github/workflows/deploy.yml`: compile, narrow ruff, pytest, then rsync and `systemctl restart` on the production host. A merge is a deploy.
- The workflow rewrites the server `.env` from the `ENV_FILE` GitHub secret. Editing `.env` on the server is temporary; persistent settings belong in SQLite via `/nugget setup` or `/nugget config`, or in the secret.
- `./deploy-remote.sh user@host [dir]` is the manual path. `SERVICE_NAME`, `SERVICE_USER`, and `ENV_FILE` select an instance; the service runs as a non-root user because the bot has shell and browser tools.
- Docker copies only `main.py`, `slack-app-manifest.json`, `bot/`, `prompts/`, and `scripts/backfill_memory.py`. Add any new runtime asset to `Dockerfile`. `data/`, `logs/`, `instances/`, and `.env` are gitignored runtime state.
