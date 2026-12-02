# roadmap: what chicen nugget takes from nephthys and gorkie

This roadmap turns the repo research into shipping work. It is ordered so each
phase is useful on its own, leaves the bot working, and has a clear test and
documentation surface. Ticketing is deliberately out of scope: chicen is a
workspace assistant, not a helpdesk.

## sources

- [`hackclub/nephthys`](https://github.com/hackclub/nephthys) (MIT): the Hack
  Club support bot. Useful for help-channel workflows, FAQ canvases, canned
  replies, anchors and quality stats.
- [`hackclub/nephthys-plus`](https://github.com/hackclub/nephthys-plus) (AGPL,
  MIT for pre-relicense contributions): the community fork. Useful for the
  asker-triggered AI first pass, the multi-helper anchor approval gate, and
  macros edited from App Home.
- [`techwithanirudh/gorkie`](https://github.com/techwithanirudh/gorkie) (AGPL):
  the agent runtime behind kyto. Useful for lazy tools, delegated agents,
  approval cards, feedback, stop/progress, skills, App Home, MCP and streaming.

Copy ideas and reimplement them for Python/Bolt. Do not copy AGPL source into
this MIT repo.

## principles

1. **quiet by default.** every new surface is opt-in or triggered by a person.
2. **one primitive, many uses.** approvals, feedback and progress are shared
   infrastructure, not per-feature hacks.
3. **measure before tuning.** quality data lands before prompt changes.
4. **degrade safely.** missing Slack scopes, empty tables, restarts and
   cancelled turns must all leave the bot answering normally.
5. **small model surface.** keep the always-loaded prompt and tool list lean.

## status

| phase | feature | status |
|---|---|---|
| 1 | turn control and progress | done |
| 2 | lazy tools (`find_tools`) | done |
| 3 | feedback and `/nugget quality` | done |
| 4 | delegated research and code exploration | done |
| 5 | approval cards for destructive tools | done |
| 6 | canvas tools, FAQ and help-channel first pass | done |
| 7 | snippets (`?name`) | done |
| 8 | on-demand skills | done |
| 9 | channel anchors with approvals | done |
| 10 | App Home | done |
| 11 | MCP servers | done |
| 12 | opt-in native streaming | done |
| 13 | documentation and release pass | done |
| 14 | message stats (noodle) | done |
| 15 | optional noodle extras | done |

## phase 1: turn control and progress

**why.** a long model turn currently cannot be stopped, and the thread sits
silent while tools run. gorkie has `/stop`, background job cleanup and a status
line; nephthys keeps helpers informed with a live ticket state.

**build.**

- `bot/ai/turns.py`: a small registry of active turns keyed by conversation,
  with owner/channel metadata and cancellation.
- `run_turn(...)` wrapper used by channel, DM, reaction and shortcut handlers.
- `/nugget stop`: cancels the caller's active turn in this thread or DM; admins
  can stop any turn in the channel.
- `bot/features/progress.py`: a single temporary "working" message, posted only
  after a short delay, updated with a human label per tool, deleted when the
  answer lands. Off for ambient/follow-up turns.
- a `progress_messages` runtime setting via `config:progress_messages`.

**done when.**

- cancelling a turn releases the conversation lock and posts one clear notice;
- a fast turn never posts a progress message;
- a slow turn shows one message that is edited, not spammed, and is cleaned up;
- existing reply paths still pass their tests.

## phase 2: lazy tools

**why.** chicen sends 64 tool schemas (about 48 KB) on every completion round.
gorkie keeps roughly 20 tools loaded and searches the rest on demand, which
cuts context, cost and tool-selection mistakes.

**build.**

- split `Toolbox` into `CORE_TOOLS` and `DEFERRED_TOOLS`;
- `find_tools(query)` searches names, descriptions and categories, returns the
  matching schemas, and marks them loaded for the next round;
- thread `loaded_tools` through `Agent.reply`, `_chat` and `_final_answer`;
- keep guest and secret-chat allowlists unchanged;
- prompt guidance: call `find_tools` before saying a capability is missing.

**done when.**

- owner turns start with the core set only;
- a deferred tool becomes callable in the same turn after `find_tools`;
- `Toolbox.definitions` still exposes the full set for introspection;
- guest and secret chats see exactly what they saw before.

## phase 3: feedback and quality

**why.** there is no signal on whether an answer was good, and the thread showed
how fast a bad loop can burn quota. gorkie records feedback against traces;
nephthys computes NPS and posts quality stats.

**build.**

- `feedback` table: message, channel, thread, user, rating, kind, body, model,
  tools, latency and cost.
- 👍/👎 reactions on bot messages record a rating; duplicates update.
- `submit_feedback` tool lets the model file a bug/praise/suggestion with the
  conversation context.
- `/nugget quality [7d]`: answer count, 👍 rate, unique raters, p50/p95 latency,
  spend, top tools, recent negative ratings with model/tool context, and reports.
- attach the model/tools to answers via a small per-turn result object, without
  changing every caller's return type.

**done when.**

- a reaction on a bot reply creates exactly one row per person per message;
- the model can file feedback without breaking the turn;
- the command works on an empty database.

## phase 4: delegated research and code exploration

**why.** one giant loop does every web, Slack and sandbox call in the main
context. gorkie delegates research and exploration to smaller agents with
restricted tools and returns a brief.

**build.**

- `bot/ai/subagent.py`: a bounded nested loop with its own system prompt,
  restricted tool allowlist, depth limit, token/round cap and budget checks.
- `delegate(kind, task)` tool: `research` (Slack + web reads) and `explore`
  (code/github reads). No posting, no writes, no recursion.
- prompt guidance and a short citation format for the returned brief.
- wire the delegated tool into the lazy-tool registry as deferred.

**done when.**

- a delegated turn can call only its allowlisted tools;
- a nested delegate call is refused;
- the main turn receives a compact answer, not the subagent transcript.

## phase 5: approval cards

**why.** both repos independently require a human click before a risky change.
chicen reads web pages and quoted Slack messages into context, so destructive
tools need a prompt-injection firewall.

**build.**

- `pending_actions` table and `bot/features/approvals.py`;
- intercept `github_write` (merge/close/delete/push), non-GET `api_request`,
  `forget`, `sandbox` delete, `bot_config` writes and `image_access` changes;
- post an Approve/Deny card with the tool, action, redacted args, requester and
  expiry; only the requester or owner can click;
- execute on approval with the original context, post the result in-thread;
- expire stale actions and fail closed after a restart.

**done when.**

- a risky call returns "pending approval" instead of acting;
- the wrong person cannot approve;
- approving runs the tool exactly once;
- denied/expired actions never run.

## phase 6: canvas, FAQ and the help-channel first pass

**why.** nephthys-plus's best product idea is a human-triggered AI answer in a
help thread, grounded in a FAQ table and the thread itself, that never closes
or resolves anything.

**build.**

- `bot/slack_canvas.py`: read, create, edit and look up canvas sections, with a
  clear error when the workspace has not granted canvas scopes;
- `faq_entries` table plus `/nugget faq add|list|remove`; the FAQ can be seeded
  from a canvas;
- `help_channels` table plus `/nugget helpchannel add|remove|list` and a mode
  (`ask` or `suggest`);
- an ephemeral "get an AI first pass" button for the asker in opted-in help
  channels; the answer is labeled beta, grounds its claims in the FAQ/thread,
  invents no links, never resolves, and offers "ask again";
- `suggest` mode offers a matching FAQ entry privately before spending an AI
  turn, falling back to the ask button when nothing matches;
- `faq_lookup` tool for ordinary chats.

**done when.**

- the bot never auto-answers a help channel;
- only the asker can press the button;
- the answer is grounded in FAQ entries and Slack search, and says so when it
  cannot find a reliable answer;
- missing canvas scopes degrade to the FAQ table.

## phase 7: snippets

**why.** nephthys's `?macro` lets helpers answer without a deploy. chicen can
use the same shape for workspace replies, onboarding text and repeated answers.

**build.**

- `snippets` table with name, body, author, uses and timestamps;
- `/nugget snippet add|list|remove` for admins/mods;
- `?name` in a channel thread replies with the snippet, expands `{user}` and
  `{channel}`, and counts uses;
- `get_snippet`/`list_snippets` tools so the model can use them deliberately.

**done when.**

- only authorized people can create snippets;
- a snippet reply is threaded and does not trigger another bot reply;
- unknown names are ignored, not errors posted in the channel.

## phase 8: on-demand skills

**why.** gorkie keeps long procedures out of the system prompt and loads them
only when a task matches. chicen's `system.md` and `ops.md` are already large.

**build.**

- `prompts/skills/*.md` with name, description and body;
- `bot/ai/skills.py`: index, keyword search, safe read, size caps;
- `skill_search` and `skill_read` tools;
- move detailed GitHub, sandbox, deploy, media and Slack-admin procedures out
  of the always-loaded prompt into skills;
- a short system-prompt section that tells the model when to load one.

**done when.**

- the prompt still contains the persona and safety rules;
- the model can find a skill by task words and read it;
- path traversal and oversized skills are refused;
- prompt tests are updated, not deleted.

## phase 9: channel anchors

**why.** nephthys keeps a pinned channel guide at the bottom of a busy channel,
and changes need multiple helper approvals. that is a good governance pattern
for welcome/help channels.

**build.**

- `anchors`, `anchor_proposals` and `anchor_approvals` tables;
- `/nugget anchor propose|approve|deny|status|on|off` with a configurable
  approval count and expiry;
- repost on a real human message, coalesced per channel, rate-limited, posting
  the new copy before deleting the old one;
- sanitize `@channel`/`@here`/usergroup broadcasts from anchor text;
- never repost for joins, leaves, topic changes or bot messages.

**done when.**

- two approvals (or the configured count) apply exactly once;
- a stale proposal expires and cannot be approved;
- a burst of messages produces at most one trailing repost;
- disabling an anchor removes the pin cleanly.

## phase 10: App Home

**why.** both repos use the Home tab as the discoverable status/config surface.
chicen's `/nugget` commands work but are hard to discover.

**build.**

- subscribe to `app_home_opened` and publish a Block Kit home;
- status: models, budget/spend, database, uptime, integrations;
- live sections: reminders/tasks, quality stats, help channels, anchors, MCP;
- buttons: refresh, open setup instructions, stop the current turn;
- publish on open and after admin changes; no HTTP server required.

**done when.**

- a missing optional integration renders as "not connected", not an error;
- the home builds from a single pure function and is unit-tested;
- the manifest documents the event.

## phase 11: MCP servers

**why.** gorkie lets people connect MCP servers and exposes their tools to the
agent. chicen has a fixed integration list; MCP makes it extensible without a
deploy.

**build.**

- `mcp_servers` table with encrypted bearer tokens, URL, enabled flag, cached
  tool list and last error;
- `bot/ai/mcp.py`: Streamable HTTP JSON-RPC client (`initialize`, `tools/list`,
  `tools/call`), timeouts, response caps and HTTPS/private-host checks;
- `/nugget mcp add|list|remove|enable|disable|refresh` (owner/admin only);
- `mcp_list` and `mcp_call` tools, deferred by default; the model lists a
  server's tools, then calls one by name (a generic surface is safer than one
  generated schema per remote tool);
- read-only tools run directly; mutating tools go through the approval card;
- redact tokens from errors and logs.

**done when.**

- a bad URL or token shows in `/nugget mcp list`, not a crash loop;
- only enabled servers appear to the model;
- every call is bounded and SSRF-checked;
- no token is ever written to logs or plaintext config.

## phase 12: opt-in native streaming

**why.** gorkie streams replies into Slack. its own TODO documents native
streaming losing whole replies, so this is opt-in and always has a normal-post
fallback.

**build.**

- `bot/slack_stream.py`: start/append/stop helpers for `chat.startStream`;
  this streams tool progress and the final answer, not individual model tokens;
- a `stream_replies` setting, default off;
- streaming for long owner/admin turns only, with a hard timeout and a fallback
  that posts the final text if the stream fails;
- never stream secret chats.

**done when.**

- a failed stream still delivers the answer exactly once;
- the setting off preserves the current behavior byte-for-byte;
- the README documents the required scopes and the risk.

## phase 13: documentation and release pass

- update README feature list, command table, tool table, env/settings and
  project layout for every phase;
- keep `prompts/ops.md` in sync with new commands/tools;
- update `AGENTS.md` with new modules, tables and test commands;
- mark roadmap phases done with the commit that shipped them;
- run `pytest`, `python -m compileall -q bot main.py` and the narrow ruff gate;
- record any deploy notes (scopes, App Home event, migrations) in the README.

## phase 14: message stats (noodle)

**why.** noodle's `message_stats` is a small, high-signal personal stat: how many
Slack messages the owner sent today, plus a 14-day average, without reading any
message content. it also makes the daily recap land better.

**build.**

- `from:<@user> on:<date>` Slack search with `count=1`; read only
  `messages.total`, never matches;
- owner token first (private channels/DMs), then boi, then the bot token;
- `message_counts` cache for finished days, so a 14-day average is one search
  per missing day, not fourteen every call;
- `/nugget messages [today|yesterday|YYYY-MM-DD]` and the `message_stats` tool;
- recap "done" appends the day's count, using a 05:00 cutoff for late recaps.

**done when.**

- a failed search reports "couldn't count", never zero;
- today is live and past days are cached;
- the 14-day average excludes the partial current day;
- no message text is stored or shown.

## phase 15: optional noodle extras

**why.** the rest of noodle's good small ideas are opt-in rituals and personal
utilities: a morning DM, an end-of-day wrap-up, the full late-recap journal,
Last.fm, freedom focus sessions, games, and an almanac.

**build.**

- scheduler jobs for `morning`, `wrapup` and `sky`, off by default and configured
  with `/nugget config`; each can be previewed now;
- morning: named day, holiday, weather, one headline;
- wrap-up: messages, commits, tasks, Last.fm scrobbles;
- sky: NOAA Kp aurora, meteor peaks, cloud/sunset check;
- recap journal table and `/nugget journal`, filed with the 05:00 cutoff;
- Last.fm now-playing/top tools with env credentials;
- almanac (`on_this_day`);
- tic-tac-toe and Connect 4 in DMs, with persisted state;
- freedom list/start/end on a device allowlist, behind the approval card;
- message count in App Home.

**done when.**

- every scheduled extra is off until enabled, and previews work without enabling the job;
- missing credentials disable the tool instead of breaking a turn;
- freedom cannot target an unlisted device;
- the recap journal is attributed to the evening the recap is about;
- no extra reads message bodies.

## verification for every phase

```bash
.venv/bin/python -m pytest
.venv/bin/python -m compileall -q bot main.py
.venv/bin/ruff check bot tests --select E9,F63,F7,F82
```

A phase is only pushed when those pass. Each phase gets its own commit and a
short README/roadmap update.
