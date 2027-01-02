# chicen nugget

chicen nugget is a slack bot for a hack club workspace. it's one process with two slack identities: the workspace bot app (`Chicen Nugget Bot`), and boi, an optional personal assistant account that talks like a real user (`Chicen Nugget Boi`).

it's built to be useful without being loud. it answers when asked, stays out of conversations that aren't its, and keeps the weird stuff, custom welcome messages, ping-group buttons, huddle summaries, voice clips — one command away.

- the bot app handles channels, mentions, thread follow-ups, slash commands, welcomer, access requests, recaps, reminders and polls.
- boi is the personal assistant. give it a slack user token and it answers your dms, group dms and mentions with a typing indicator.

they share one sqlite database, one toolbox and one memory. socket mode only, so there's no public url, no web server and no separate database to babysit.

if something feels off, `/nugget doctor` is the first stop. it checks scopes, tokens, sqlite, browser, github, sandbox, storage and models.

## what it does

- mentions, name calls like "hey nugget", dms, group dms, thread follow-ups and optional ambient replies with a per-channel whitelist
- quoted and shared messages: Slack hides the original in attachments, so it is read back into the prompt as a quote instead of being dropped
- dm chats: one thread per conversation, with `/nugget chats`, `/nugget chat new` and follow-up detection
- secret chats: `/nugget secret` keeps a conversation in memory only, read-only tools, discreet notification previews and an opt-in `--burn`
- search across slack messages and files, plus channel join, leave, create, topic, invite and pin tools
- reaction shortcuts and message shortcuts for research, explain, thread tldr and question answering
- reacts to the message it is answering with workspace emoji, with its reply or instead of one. it can only use names from the checked list in `prompts/workspaces/` and a few standard ones
- persistent code sandboxes with file edits, background jobs, uploads and branch push
- github reads and writes: prs, issues, comments, reviews, close/reopen, merge and push
- optional watchers: GitHub Actions failures, GitHub notifications, new email and URL uptime
- headless chromium for pages that need javascript, clicking or forms
- optional api tokens for vercel, cloudflare, notion, linear, sentry, resend, openai and anthropic
- separate bot, boi and code models, with fallbacks and runtime switching
- lazy tool loading: only everyday tools are sent on every round; `find_tools` loads the domain-specific ones (sandbox, browser, GitHub writes, Google, media, MCP) when a task needs them
- answer feedback: 👍/👎 reactions on a bot reply are stored with the model, tools, latency and cost that produced it, and `/nugget quality` reports the last 7 days
- delegated helpers: `delegate` runs a separate read-only research or code-exploration loop and returns a compact brief instead of filling the main thread with every lookup
- approval cards: destructive tool calls (GitHub writes, non-GET API requests, memory deletion, sandbox deletion, config changes) stop at an Approve/Deny card that only the requester or owner can click
- help-channel first pass: an opt-in channel offers the asker a beta AI answer grounded in the FAQ and the thread, with citations and a human-still-confirms label; the bot never answers or resolves on its own
- Slack canvases and a workspace FAQ: read/create/edit canvases, and import a canvas's question/answer pairs into `/nugget faq`
- snippets: `/nugget snippet add welcome hey {user}, welcome!` gives staff a `?welcome` canned reply, with use counts and no deploy
- on-demand playbooks: long procedures (GitHub, sandboxes, deploy, media) live in `prompts/skills/` and are loaded with `skill_search`/`skill_read` instead of sitting in every prompt
- channel anchors: a pinned guide that is reposted when a busy channel buries it, with text changes gated behind two admin approvals
- App Home: a private per-user tab with a greeting and day summary, an overdue/due-soon alert, today's calendar for private operators, a compact this-week progress line with completion streak, inline task/reminder quick add plus a Set reminder modal with teaching empty states, task checkboxes and reminder snooze/cancel menus, a compact quiet-mode toggle, a daily command launcher, a "Message nugget" DM shortcut, and one clearly separated admin card at the bottom (setup status and today's spend, with Setup and Status buttons that DM the full panels); members never see the admin card
- message stats: `/nugget messages` and the `message_stats` tool count the owner's Slack messages (total only) with a cached 14-day average; recap completion adds the day's count
- optional morning/wrap-up/sky DMs; Last.fm tools; an almanac; DM games; freedom focus sessions; a recap journal (`/nugget journal`); and scheduled AI tasks that run a prompt later
- MCP servers: the owner can connect HTTPS MCP endpoints, cache their tool list, and let the model call read-only tools directly while mutating tools go through the approval card
- opt-in native streaming: owner/admin threads can stream tool progress and the final answer into Slack, with a normal-post fallback if the stream expires
- posting in the owner's name, either as a customized bot message or from their real account
- one visible chat identity: replies in channels, group DMs and the bot app's DMs are delivered by the bot app under Boi's name and avatar, while Boi still provides typing and the 1:1 user DM
- an owner-only private control channel with both bots, answered like a DM (`/nugget control create`)
- jev, a small classifier that decides whether an unaddressed message deserves a reply
- images, charts, powerpoint decks, recaps and polls
- custom workspace and standard emoji export: `/nugget emoji export :peak:` or `:bald_man:` sends a downloadable png, privately in channels and as a normal file in DMs
- custom welcome messages with per-channel overrides, thread replies and ping-group join/leave buttons
- spawned interactive buttons: ask in chat to spawn a ping-group join/leave button in the current channel (at its root by default), resolving the Slack usergroup by @handle, name, mention or id; clicks reply privately to the clicker. You can also ask it to spawn a live button poll (with close button), a sign-up/RSVP list (capacity, waitlist auto-promotion, close button, optional auto-close deadline and live roster), a multi-slot shift claim board, a one-person task claim button, a multi-role ping-group picker, a live counter, a raffle with random winner draw, a check-in/acknowledgement board, a link button, an info button that DMs the presser, a modal form button with stored submissions, an anonymous suggestion box, a tier-2 access request button, a channel-invite button, or a personal reminder button
- chat-managed workspace settings: channel bookmarks (list/add/edit/remove), workspace snippets (list/add/remove), FAQ (list/search/add/update/remove/clear/import from canvas), help channels, channel anchors (proposals and approvals), scheduled AI tasks, native Slack scheduled messages, bot bans (list/ban/unban), ping groups (list/members/create/rename/enable/delete/add/remove), and channel rename/archive/unarchive (bookmarks use the app's `bookmarks:read`/`bookmarks:write` scopes, so reinstall from the manifest after updating)
- timers, alarms, reminders, tasks and durable notes for boi and the bot
- post-huddle summaries from slack ai notes
- ordered fallback models on any OpenAI- or Anthropic-compatible endpoint when the main provider is unavailable, with per-model tool calling
- `/nugget stop` cancels the reply that is running in this thread, and turns that use tools show one temporary status line instead of silence
- `/nugget mute` stops every reply to you until you unmute. `/nugget mute here` (admin) quiets the current channel or thread until someone @mentions the bot, and `/nugget unmute here` or a real mention wakes it. a message starting with `# ` is ignored, always, as a one-message opt-out

## how it fits

```text
slack --socket mode--> bot app (xoxb / xapp) --> features, scheduler, slash commands
  |
  +--- user websocket --> boi (xoxc / xoxd) --> personal replies + typing
```

the bot app owns everything that needs app scopes: events, buttons, slash commands. boi is a normal slack session, so it can see what that user sees, post as itself and send typing frames slack renders natively.

the accounts are separate tokens, but they share the same code, database and tools. boi can't act through the bot app, and the bot app can't act through boi.

### boi's account

boi connects to `wss://wss-primary.slack.com` with a browser session token (`xoxc-...`) and matching cookie (`xoxd-...`). that's not an app token and there's no oauth install.

keep the two identities visually distinct. the bot app shows Slack's `APP` badge and is named `Chicen Nugget Bot`; boi's own user account has no badge, and its display name defaults to `Chicen Nugget Boi`. set `BOI_NAME` to change that default, or run `/nugget boi name <name>` to rename the live account. the chat rename is stored in SQLite, so the prompt and `/nugget accounts` follow it. startup enforces the configured name (`BOI_NAME` or the saved rename), so a manual Slack rename is temporary. `/nugget boi` shows both identities and their ids.

the `Sent by` line under an owner-name post is a disclosure, not a second bot: it names the identity that actually composed the message. the app credits itself, boi credits itself. it never means both accounts sent it.

chat replies use one visible identity. in channels, group DMs, the bot app's own DMs and the private control channel, the **bot app sends the final message under Boi's name and avatar** (`chat:write.customize`). that keeps the app's feature set and badge but reads as Boi. `send_dm` and `post_message` with `as_user=false` use the same delivery. the Boi user account still sends typing indicators and carries the user session for search, presence and a 1:1 DM with Boi. that 1:1 DM is the exception: only the Boi account can post there. native streaming is off while Boi is configured because Slack's stream API cannot carry the custom name.

### control channel

`/nugget control create` makes a private channel with you, the bot app and Boi, and remembers it. every message there is answered like a DM, with no mention needed. use `/nugget control set #channel` for an existing private channel, `/nugget control status` to see it, and `/nugget control off` to stop treating it specially. if no control channel is set, startup adopts a private channel named `agentic-helpers` (change it with `CONTROL_CHANNEL_NAME`, or set that to `none` to disable adoption) when it already has you, the bot app and Boi. `CONTROL_CHANNEL_ID` is the env fallback for a fresh host.

you can split the credentials: `SLACK_USER_TOKEN` (ideally `xoxp`) handles api calls and search, while `SLACK_WEB_TOKEN` + `SLACK_WEB_COOKIE` handle presence and typing. if the web pair is empty, boi falls back to the user token and cookie.

- typing: a typing frame goes out every 2.5 seconds while the model runs.
- messages: bots, its own messages, the bot account, duplicate timestamps and unrelated thread chatter get ignored.
- group dms: boi answers when someone `@mentions` it. private dm history and group history stay separate.
- threads: in channels boi follows a thread it already answered, so a follow-up question doesn't need another ping. threads the bot app owns stay with the bot app. dm threads stay in the thread they started in.
- dm chats: each dm conversation gets its own thread, rooted at the message that started it. `/nugget chats` lists them, `/nugget chat new` starts one, and `/nugget secret` starts a chat that is never saved. secret replies use a generic notification fallback so previews don't show the text.
- context: mentions carry the last few channel or thread lines, so a one-word ping like "advice?" still knows what it's about.
- reconnects: slack sends a `reconnect_url` frame, and the gateway falls back to `client.getWebSocketURL` with exponential backoff.
- presence: it asks slack for `auto` presence. slack still marks human accounts away after about ten minutes.
- isolation: workspace admin actions stay on the bot app. a stolen user session can't approve access or change settings.
- boi has the same toolbox as the bot: reminders, timers, alarms, tasks, notes, calendar, email, weather, files and code.

treat `xoxc` and `xoxd` like passwords. they grant full access to the account, including private channels. to rotate them, sign out and back in, then update the env.

if boi uses an `xoxp` token, install the app with the manifest so the user scopes include channel/IM history and read access, user lookups, DND, usergroups and file uploads. an `xoxc` web session already carries the account's own access.

`AUTO_JOIN_CHANNELS` joins only the public channel ids you list, on startup. leave it empty and it joins nothing. no wildcard. `CHAT_CHUNK_DELAY_SECONDS` and `CHAT_CHUNK_MAX` control long-reply splitting: replies under 700 characters stay in one message even with several paragraphs, and long replies default to at most two messages. set `CHAT_CHUNK_MAX=1` to never split. `QUIET_HOURS` and `PROACTIVE_DAILY_CAP` gate ambient replies.

### posting in the owner's name

`as_user=true` on `send_dm` or `post_message` posts with the owner's display name and avatar, then adds a small muted `Sent by` line. pass `signature=false` to skip that line when the owner explicitly asks.

- the `Sent by` line names the identity that composed the message: the bot app credits itself, boi credits itself. it is not a second bot joining, and it is not a claim that both accounts were involved.
- default: the bot app does it with slack's `chat:write.customize` scope. no personal token is needed. the message keeps the small `APP` badge; that's expected.
- native: if the owner adds their own user token with `/nugget setup slack`, the same call posts from their real profile with no badge.

if slack still shows the bot's own name and avatar, the app wasn't reinstalled after the scope was added. reinstall it. the native token is optional.

## quick start

### 1. make the slack app

1. open <https://api.slack.com/apps>, choose **create new app**, then **from an app manifest**.
2. pick the workspace and paste [`slack-app-manifest.json`](slack-app-manifest.json).
3. install the app and approve the scopes.
4. in **app home > messages tab**, enable **allow users to send messages from the messages tab**.

after changing scopes or events, paste the manifest again and reinstall. saving alone doesn't update the installed token.

### 2. grab the credentials

| value | where to find it |
|---|---|
| `SLACK_BOT_TOKEN` (`xoxb-...`) | oauth & permissions > bot user oauth token |
| `SLACK_APP_TOKEN` (`xapp-...`) | basic information > app-level tokens, with `connections:write` |
| `OWNER_USER_ID` (`U...`) | your profile > more > copy member id |
| `SLACK_USER_TOKEN` | optional, for boi (`xoxp` or `xoxc`) |
| `SLACK_USER_COOKIE` (`xoxd-...`) | optional, required with an `xoxc` boi token |
| `SLACK_WEB_TOKEN` | optional, `xoxc` session for typing/presence |
| `SLACK_WEB_COOKIE` (`xoxd-...`) | optional, required with `SLACK_WEB_TOKEN` |
| `SLACK_OWNER_TOKEN` | optional, for native posts in the owner's name and full message counts |
| `SLACK_OWNER_COOKIE` (`xoxd-...`) | optional, required with an `xoxc` owner token |

### 3. configure

```bash
cp .env.example .env
```

the minimum is:

```dotenv
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
OWNER_USER_ID=U012ABCDEF
TIMEZONE=Europe/Amsterdam
AI_API_KEY=sk-hc-v1-...
```

the full list of variables, defaults and comments lives in [`.env.example`](.env.example). don't paste secrets into chat.

### 4. run it

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

a healthy start logs `online as bot user ...`. if boi is configured you also get `user token active as ...`.

### 4b. docker

```bash
cp .env.example .env
docker compose up -d --build
```

the compose file mounts `data/` and `logs/`, so sqlite and logs survive restarts. the image already installs chromium for the browser tools.

### 5. invite the bot

invite it to the welcome, logs and panel channels, plus the private tier-2 channel. slack only lets an app add members to a private channel it's already in.

## connect things from chat

run `/nugget setup`, or ask the bot to open the setup panel. secrets go into slack modals, never normal messages.

you don't have to type the slash command either. talk to it normally in a dm:

- `nugget start a secret chat about rust` starts one, `/nugget end` or `nugget end` closes it.
- `nugget set up welcomer` starts a guided setup: it asks the questions one at a time in chat and saves each answer as you go. the same works for `setup ai`, `setup voice`, `setup images`, `setup watchers`, `setup storage`, `setup channels` and `setup fallback`.
- any other `/nugget` subcommand works the same way (`remind 10m standup`, `chat new project`, `config welcomer off`, `chats`, `stats`, `help`).

credentials still go through the modals. say `nugget setup github` and it dms you the button panel instead of asking for a token in chat.

| integration | command |
|---|---|
| google workspace | `/nugget setup google` |
| mac companion | `/nugget setup mac` |
| github | `/nugget setup github` |
| email (imap) | `/nugget setup email` |
| api keys | `/nugget setup apis` |
| ai and behavior | `/nugget setup ai` |
| voice | `/nugget setup voice` |
| images | `/nugget setup images` |
| welcome & ping group | `/nugget setup welcome` |
| fallback ai | `/nugget setup fallback` |
| watchers | `/nugget setup watchers` |
| storage | `/nugget setup storage` |
| auto-join channels | `/nugget setup channels` |
| your slack profile | `/nugget setup slack` |
| status | `/nugget setup status` |
| remove credentials | `/nugget setup disconnect <name>` |

settings land in sqlite (`data/bot.db`) and override env values. env stays as a fallback for fresh deploys and ci.

the mac companion bridge carries a bearer token that can run commands on your mac. a remote bridge URL must use `https` (cloudflared or ngrok); plain `http` is accepted only for loopback.

the panel also has AI & behavior, voice, images, welcome, fallback ai, watchers, storage and auto-join. those write runtime settings instead of requiring an env edit.

### voice

incoming slack voice messages are transcribed automatically when you DM the bot, mention it, or reply in a thread. it uses `openai/gpt-audio` first, then `google/gemini-2.5-flash`. whisper is only tried on non-hack-club endpoints because the proxy doesn't expose `/audio/transcriptions`. make sure the app has `files:read` and is reinstalled after manifest changes.

outgoing voice uses qwen3 tts through hack club ai's replicate proxy:

- `/nugget speak <text>` generates a clip and posts it.
- asking the bot to "say it out loud" or "send a voice message" uses the `speak` tool.
- `/nugget setup voice` changes the preset voice, language, style, character cap and transcription models.
- clips post as playable audio files. slack's public api does not expose native voice-note bubbles for apps.

if tts is off, check `TTS_MODEL`, `AI_API_KEY` and `TTS_VOICE`.

### welcome & ping group

`/nugget setup welcome` edits the public welcome, welcome DM, watched channels, ping group id and prompt. placeholders are `{user}`, `{channel}`, `{bot}` and `{name}`.

options:

- auto-add new members to the ping group
- put a join/leave ping-group button in the public welcome or a thread reply
- send a welcome DM with the tier 2 access button, plus a leave button when they were auto-added (off by default: `welcome_dm_enabled`)
- ask them in a DM to join the ping group (off by default: `usergroup_prompt`)
- per-channel welcome and DM overrides

per-channel overrides are optional: pick a channel and set a custom public message or DM. the channel also has to be in the watched list.

use `/nugget pinggroup panel` to post a permanent join/leave panel in a channel. the buttons work for everyone and reply privately.

### tier 2 access

`/nugget access` opens the request modal. requests go to `ADMIN_CHANNEL_ID` (or the access panel channel), and admins get approve/deny buttons. the cooldown is a **seven-day minimum** between requests. `/nugget pending` lists open requests.

the `manage_channel` tool can `kick` or `remove` a member from a channel when the owner/admin asks. it won't kick the owner, the bot, or the person asking.

### images

`/nugget setup images` picks the nano banana model, fallback and the per-image budget charge.

| option | model | tradeoff |
|---|---|---|
| nano banana 2 | `google/gemini-3.1-flash-image` | default, balanced |
| nano banana 2.1 | `google/gemini-nano-banana-2.1` | newer, better |
| nano banana pro | `google/gemini-3-pro-image` | best, slowest and priciest |
| nano banana 2 lite | `google/gemini-3.1-flash-lite-image` | cheapest and fastest |
| gpt image 2 | `openai/gpt-5.4-image-2` | OpenAI, strong |
| gpt image mini | `openai/gpt-5-image-mini` | OpenAI, cheaper |

the cost field only affects the bot's internal `/nugget budget`, not the provider's bill. runtime choices override `IMAGINE_MODEL` / `IMAGINE_FALLBACK_MODEL` / `AI_IMAGE_COST_USD`.

the `generate_image` tool can also edit existing images (owner/admin only). pass up to four `reference_images`: `me`/`owner`/`@name`/a user id for a Slack profile picture (pfp), `attached` for an image on the triggering message or in the thread, a Slack file id or Slack file URL, or a public image URL. for example, "add a santa hat to my pfp" edits the caller's actual Slack avatar with the configured image model and posts the result in the thread.

for overlays that don't need an AI model, the `overlay_image` tool (owner/admin only) fetches an image/emoji/SVG sticker and composites it locally with Pillow (no image model cost). `base` and `overlay` accept the same image references, `overlay` can also be an emoji shortcode like `:santa:` or a Unicode emoji, and SVG overlays render through headless Chromium. optional placement/scale/rotation/opacity/flip parameters let you position the overlay (default `top`, 45% of the base width).

### emoji export

`/nugget emoji export :peak:` downloads a custom workspace emoji as a square png. standard unicode emoji work too, either by shortcode (`:bald_man:`) or by picking the emoji itself (`🤫`). `:peak:` alone works too, and you can pass up to five names or use `--size 512`, `--bg white`, `--bg black` or `--bg '#101010'`.

- in a channel the png is previewed in an ephemeral message only the person who asked can see, and their message gets a ✅ reaction when it's done. slack only shows private files to people who can already access them, so the same png also lands in their dms as a normal downloadable file
- in a dm it is a normal file message
- transparency is preserved by default. `--bg` flattens it onto a solid color if you want a normal image background
- animated gifs export their first frame
- standard unicode emoji are not workspace assets, so they are resolved from Slack's emoji names and rendered from a pinned high-resolution Noto emoji set, with Slack's own standard-emoji CDN as a fallback
- the `export_emoji` tool does the same from chat, so "boi export this :peak:" or a reply to a message containing a custom or standard emoji works too
- the bot reads the workspace emoji list with the `emoji:read` scope. if the app was installed before that scope existed, reinstall it from the manifest; until then the public flaron directory is used as a fallback

### huddles

slack has no public api to start or join a huddle. the bot can read the post-huddle AI transcript instead:

- `/nugget huddle` reads the latest huddle with AI notes in the current channel and summarizes it privately.
- it uses the same `xoxc`/`xoxd` web session as boi (`SLACK_WEB_TOKEN` / `SLACK_WEB_COOKIE`, or `SLACK_USER_TOKEN` / `SLACK_USER_COOKIE`). because that session belongs to the owner, the command is owner-only; admins need `ADMIN_PRIVATE_ACCESS=true`.
- it only works when someone turned on slack AI notes for that huddle. no notes means no transcript.
- the endpoint is undocumented and can break if slack changes it.

live joining is not supported: slack does not expose huddle audio to apps, and bot users cannot join huddles.

### google

google uses a desktop oauth client so it works on a headless vps:

1. open the [google auth platform](https://console.cloud.google.com/auth/overview). if your console offers **personal mode** ([onboarding page](https://console.cloud.google.com/auth/overview/personal)), use it: it creates the project and oauth client in one step and skips verification, the unverified-app screen and the 7-day refresh-token expiry.
2. otherwise finish the app setup with audience **external**, then add your gmail address under [audience → test users](https://console.cloud.google.com/auth/audience). testing works but google expires test-user grants after 7 days, so you will reconnect weekly with `/nugget setup google link`.
3. create an oauth client of type **desktop app** and copy the client id and secret (google shows the secret once).
4. in that project, enable the [calendar](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com), [gmail](https://console.cloud.google.com/apis/library/gmail.googleapis.com), [drive](https://console.cloud.google.com/apis/library/drive.googleapis.com), [docs](https://console.cloud.google.com/apis/library/docs.googleapis.com), [sheets](https://console.cloud.google.com/apis/library/sheets.googleapis.com), [tasks](https://console.cloud.google.com/apis/library/tasks.googleapis.com), [slides](https://console.cloud.google.com/apis/library/slides.googleapis.com), [people](https://console.cloud.google.com/apis/library/people.googleapis.com), [search console](https://console.cloud.google.com/apis/library/searchconsole.googleapis.com) and [analytics](https://console.cloud.google.com/apis/library/analyticsdata.googleapis.com) apis.
5. run `/nugget setup google`, paste the client id and secret, then open the auth link on your own machine. desktop clients need no redirect uri entry; `http://localhost:9876/oauth2callback` works automatically.
6. leave every scope checkbox ticked, then approve. google redirects to localhost and shows an error page; copy the full url from the address bar and paste it into the modal.
7. the bot exchanges the code server-side and stores a refresh token. it checks each API immediately and names whichever one failed. `/nugget setup google test` re-runs those checks later.

the tools cover calendar, gmail, drive, docs, sheets, slides, tasks and contacts: `google_calendar` (agenda, calendars, create/update/delete, recurrence, reminders, Meet links, RSVP, free/busy, free-slot search), `gmail` (search, read, send, reply in-thread, drafts, labels, stars, archive, trash, delete, move, attachments into a sandbox; pass `message_ids` for batch actions), `google_drive` (search, read, upload from a URL/text, share), `google_docs` (create, append, read), `google_sheets` (read, append, update, create), `google_slides` (read, create with title/body slides), `google_tasks` (list, add, complete, delete), `google_contacts` (search a contact for an email), `google_search_console` (sites, top queries/pages) and `google_analytics` (GA4 top pages or realtime users; needs a property id).

scopes: `calendar`, `gmail.modify`, `drive`, `tasks`, `contacts.readonly`, `webmasters.readonly`, `analytics.readonly` (Docs, Sheets and Slides are reached through the Drive scope; the account address comes from the gmail profile). to revoke, remove the app from your google account and run `/nugget setup disconnect google`.

a separate **Google API key** (`GOOGLE_API_KEY`, or the field under `/nugget setup apis`) enables `google_api`: YouTube channel stats and latest video, Maps travel time and place search, Translate, and Books. enable YouTube Data API v3, Directions API, Places API, Cloud Translation API and Books API in the same cloud project, then create the key under Credentials.

### mac

run `scripts/mac_companion.py --token <long-random-secret>` on the mac, expose it with a cloudflare tunnel or ngrok, then run `/nugget setup mac`. it can check battery and volume, open apps, files and urls, send notifications, read the clipboard, lock, sleep, speak and run applescript or shell commands.

the bridge is a root-equivalent capability, so it **requires** `--token`, listens on `127.0.0.1` by default, and refuses `run`/`applescript` unless you pass `--allow-shell`. only tunnel it if you accept that anyone with the token can run commands as your mac user.

### github

a github token is optional for public reads. with one you get notifications, a higher rate limit and `github_write` in dms:

- `create_pr`
- `create_issue`
- `comment`
- `review` with `APPROVE`, `REQUEST_CHANGES` or `COMMENT`
- `close` / `reopen`
- `merge`
- `push_branch` with `open_pr=true`

for writes, use a fine-grained token with **contents: write**, **pull requests: write** and **issues: write**. classic tokens need `repo`.

`close`, `merge` and `push_branch` require `confirm=true` and an explicit request from the owner. push blocks `main`/`master`, never force-pushes, and sends the token through `git askpass` so it doesn't land in `.git/config` or logs.

set `WATCH_GITHUB_CI=true` and the scheduler will DM you when a new Actions run fails in the configured repo. quiet hours and `PROACTIVE_DAILY_CAP` apply.

### watchers

all watchers are opt-in, baseline on first run, dedupe by id/uid, and honor quiet hours plus the daily cap.

```dotenv
WATCH_GITHUB_CI=true
WATCH_GITHUB_NOTIFICATIONS=true
WATCH_EMAIL=true
WATCH_URLS=https://example.com,https://status.example.com
```

- GitHub CI: new failed Actions runs.
- GitHub notifications: new unread notifications.
- Email: new unread IMAP mail with subject/from/snippet.
- URLs: DMs when a URL goes down or comes back.

intervals are separate: `WATCH_GITHUB_CI_INTERVAL`, `WATCH_GITHUB_NOTIFICATIONS_INTERVAL`, `WATCH_EMAIL_INTERVAL`, `WATCH_URL_INTERVAL`. email watcher needs `/nugget setup email`; GitHub ones need `/nugget setup github`.

### email

imap works with gmail and fastmail app passwords. use an app password, not your account password.

### api keys

`/nugget setup apis` stores optional tokens for vercel, cloudflare, notion, linear, sentry, resend, openai and anthropic. boi can call them with `api_request`, using the service's real docs for path and body. tokens live in sqlite and are never echoed back. the same modal also takes a **Google API key** for `google_api` (YouTube, Maps, Translate, Books).

env fallbacks: `VERCEL_TOKEN`, `CLOUDFLARE_API_TOKEN`, `NOTION_TOKEN`, `LINEAR_API_KEY`, `SENTRY_AUTH_TOKEN`, `RESEND_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`.

mcp servers aren't wired yet. for now it's these presets plus the built-in google, github, email and mac integrations.

## models

| job | default | fallback |
|---|---|---|
| bot chat | `deepseek/deepseek-v4.1-flash` | `anthropic/claude-haiku-5.5` |
| boi quick chat | `anthropic/claude-haiku-5.5` | `openai/gpt-6-luna` → sonnet |
| boi chat | `anthropic/claude-sonnet-5.5` | `openai/gpt-6.1-sol` |
| code turns | `anthropic/claude-sonnet-5.5` | `openai/gpt-6.1-sol` |

short/simple Boi messages use the quick model (`AI_ASSISTANT_FAST_MODEL`, default `anthropic/claude-haiku-5.5`), then luna (`AI_ASSISTANT_FAST_FALLBACK_MODEL`), then the main Boi model; anything that needs tools, code or a longer answer goes to the main Boi model. set it empty to disable the fast path. `AI_CODE_MODEL` is set by default. a `sandbox`, `github_write`, `browser`, `api_request`, `run_code`, `inspect_code` or `clone_repo` call switches the rest of that turn to the code model. a message only starts there when it is clearly about code (a PR, a repo, a file name, a traceback, or two code words together), and only the message itself counts, not the channel lines around it. normal chat stays on the identity model.

### chat providers

the main chat endpoint (`AI_BASE_URL`) and the fallback can each speak either protocol:

- **OpenAI-compatible** — `POST /chat/completions`: Hack Club AI, OpenRouter, LiteLLM, 9router, Ollama/llama.cpp, OpenAI.
- **Anthropic-compatible** — `POST /v1/messages`: Claude, z.ai, DeepSeek's Anthropic API, Anthropic-compatible proxies.

`AI_PROVIDER=auto` (default) detects the protocol from the URL: anything containing `anthropic` or ending in `/messages` uses Messages, everything else uses chat completions. set `AI_PROVIDER=openai` or `AI_PROVIDER=anthropic` to force it, and use the same choice in `/nugget setup ai`. Anthropic base URLs may include or omit `/v1`; the bot normalizes them. tool calling, images and multi-round agent turns work on both protocols.

voice, images and web-search helpers are Hack Club AI features (the Jev gate is too, but has its own fallback, see below). if the main provider is not HCAI, those tools degrade or stay off; semantic memory also needs an OpenAI-compatible embeddings host (`AI_EMBEDDING_BASE_URL` / `AI_EMBEDDING_API_KEY`).

### fallback ai

when the main provider is unavailable, the bot can switch to any OpenAI-compatible or Anthropic-compatible chat endpoint: 9router, LiteLLM, OpenRouter, Claude, z.ai, a local llama.cpp server, etc. configure it with `/nugget setup fallback` (including the API style dropdown) or `AI_ROUTER_BASE_URL`, `AI_ROUTER_API_KEY`, `AI_ROUTER_MODELS` (comma-separated; there is no default) and `AI_ROUTER_PROVIDER` (`auto`, `openai`, `anthropic`). models are tried in order. when a model rejects a request for exceeding its context window (413/context length), the bot retries that same model once without tools, with only the core prompt and trimmed history and a smaller output budget, before moving to the next model. tool calling is off by default. `AI_ROUTER_SUPPORTS_TOOLS=true`, the "tool calling default" checkbox in `/nugget setup fallback`, or `/nugget config ai_router_supports_tools on` turns it on for models without an override; `AI_ROUTER_MODEL_TOOLS` (or `/nugget config ai_router_model_tools model-a=on,model-b=off`) overrides individual models, and `*` wildcards work (`deepseek/*=off`). a bare value turns tools on only for the matching models and off for the rest, so `/nugget config ai_router_model_tools deepseek 4.1 flash free` maps casual wording to the configured model id. only enable tools for models you trust with the bot's Slack, GitHub and repo tools. these are normal runtime overrides, so you can also just ask the bot in chat ("turn on tools for deepseek 4.1 flash free in the fallback"): it matches casual model names against the configured fallback models and does the same. `/nugget doctor` (or `/nugget sysinfo`) show which fallback models currently have tools. voice and images still need HCAI quota.

the bot distinguishes a daily HCAI limit (a 429 `Daily spending limit ...`, blocked until 00:00 UTC) from HCAI's own upstream billing problems (402 OpenRouter/TypeSafe credits, retried silently every 5 minutes with no ETA). it DMs the owner once per reason per UTC day, and `/nugget doctor` (or `/nugget sysinfo`) show the current reason. the core prompt also receives the live quota state, so the bot can explain the `my hack club ai daily budget is empty` footer as its own daily HCAI account cap, not the speaker's personal AI plan, and give the reset time instead of saying it can't check. for other main providers, transient errors (429, 5xx, timeouts, 402) and context-window errors also try the fallback, without writing HCAI quota state. while an HCAI outage is known, a watcher probes the primary every 5 minutes and DMs the owner once per UTC day when HCAI answers again. free models (`:free`, `-free`) are priced at zero in the budget tracker.

the API key is stored in SQLite, never in chat or git.

semantic memory uses `AI_EMBEDDING_MODEL` (default `qwen/qwen3-embedding-8b`). new turns are embedded in the background, and `search_memory` searches by meaning. to index old history:

```text
/nugget memory backfill 500
```

or from the server:

```bash
.venv/bin/python scripts/backfill_memory.py 1000
```

`/nugget memory status` and `/nugget memory search <query>` are also there.

change them at runtime:

endpoint-affecting settings are owner-only even when the caller is an admin: `ai_router_base_url`, the router model/tool switches, `mac_bridge_url`, `imap_host`/`imap_port`/`imap_user`, `repo_url`, `github_username`, `google_client_id`, `google_redirect_uri` and the recap channels. those decide where the owner's prompts, mail, Mac bridge, GitHub pushes or personal recaps go, so an admin cannot redirect them.

URL-valued settings (`ai_router_base_url`, `mac_bridge_url`, `google_redirect_uri`, `watch_urls`, `repo_url`) are checked when you set them, in both `/nugget config` and `/nugget setup`: plain http(s) only with no credentials in the URL, https required for remote bridge/redirect/watch links (loopback may use http), and `repo_url` also accepts the `owner/repo` shorthand. `off` clears a URL setting instead of storing a placeholder.

```text
/nugget config ai_model ...
/nugget config ai_assistant_model ...
/nugget config ai_code_model ...
```

### dm chats and secret chats

DMs used to be one endless conversation. Now each DM chat is its own thread, rooted at the message that started it, and `/nugget chats` keeps a small index.

- `/nugget chat new [title]` (or `/nugget newchat [title]`) always starts a new thread. So does saying "new chat ...".
- otherwise a main-DM message continues the active chat if it lands within `DM_THREAD_MINUTES` (default 5) and looks like a follow-up ("and...", "what about...", a short reply to a bot question). A cold or unrelated message starts a new thread. `DM_THREAD_CLASSIFIER=true` lets Jev decide the borderline ones.
- replying inside a thread always stays in it.
- `/nugget forget` wipes the active chat; `/nugget forget 10` wipes just its last 10 stored turns (DMs — Slack does not run developer slash commands inside threads); `/nugget forget everything about <topic>` wipes matching notes and turns (for the owner: across every saved chat); `/nugget forget all` wipes every DM chat. The AI can do the same by calling `forget` with `count`, `query` (and `scope: "all"` for every saved chat), `note_id` or `topic`. These also clear Boi's parallel memory for the same chat.
- Slack does not allow developer slash commands inside threads. In a channel, mention the bot in the thread and ask it to forget, or use `/nugget forget` to clear every AI thread in the channel.
- `DM_CHATS=false` restores the old single-timeline DM behavior. Secret chats still work and stay secret.

`/nugget secret [title]` starts a chat that is not saved. Plain words work too: "start a secret chat", "end the secret chat", "burn this chat".

- it is a thread, started by the bot. saying "start a secret chat" uses that message as the root; `/nugget secret` posts its own root and immediately replies in the thread. a later main-DM message is quoted into the thread before the answer, because Slack cannot move a user's message into a thread.
- no rows in `messages`, no embeddings, no memory/notes in the prompt. Turns live in process memory (`SECRET_CHAT_TTL_MINUTES`, default 120) and a restart forgets them.
- the only thing on disk is a marker row `dm_secret_threads (user_id, thread_ts, expires_at)` that lasts until you end the chat. It stores no content; it stops a restart from silently treating an old secret thread as a normal, saved chat.
- tools are read-only: `SECRET_CHAT_TOOLS=web` (default) allows `search_web`, `fetch_url`, `get_weather`, `roll_dice`, `nugget_fact` and `magic_8ball`; `none` disables tools. Nothing can post, save, schedule, email or upload.
- `SECRET_CHAT_DISCREET=true` sends the body in Block Kit with a generic `SECRET_PREVIEW_TEXT` fallback, so phone notifications, the DM list and thread previews don't show the message. The actual text is only in the opened message.
- `/nugget end` ends it and wipes memory. `/nugget end --burn` also deletes the bot's own messages with `chat.delete`. Your own messages stay: a bot token can't delete them.
- slack still stores the conversation, and the model provider still sees it. this is "the bot won't remember", not "nobody can see it".

## tools

the tool list is lazy. every completion round gets the everyday tools (chat, Slack search, memory, reminders, weather, web reads, small tasks), while domain-specific or destructive ones stay in a deferred catalog. when a task needs one, the model calls `find_tools("merge a pull request")`; the matching schemas come back and become callable in the same turn. this keeps the per-round context around 20 KB instead of 55 KB, and makes adding new tools cheaper.

the split lives in `Toolbox.DEFERRED_TOOLS` (`bot/ai/tools.py`). new tools are always-on by default, so a half-built feature is never hidden by accident; add the name to the deferred set only when it is domain-specific or expensive to describe. guests and secret chats keep their existing allowlists and never see `find_tools`.

`delegate` is for the long questions: it runs `bot/ai/subagent.py` with its own short prompt, a read-only allowlist and an eight-round cap, then returns one brief. `research` gets Slack and web reads; `explore` gets `inspect_code`, `clone_repo`, GitHub reads and only the read actions of `sandbox`. It cannot post, write, or delegate again, and it shares the normal budget checks.

| group | tools |
|---|---|
| web | `search_web`, `fetch_url`, `http_status`, `hacker_news`, `ocr_document`, `browser` |
| code | `inspect_code`, `clone_repo`, `sandbox`, `run_code`, `github_info`, `github_write`, `hackatime_stats`, `system_diagnostics` |
| slack | `search_slack`, `fetch_slack_message`, `thread_permalink`, `summarize_thread`, `get_channel_history`, `lookup_user`, `fetch_user_avatar`, `lookup_channel`, `manage_channel`, `send_dm`, `post_message`, `slack_status`, `slack_dnd`, `slack_react`, `slack_activity` |
| personal | `google_calendar`, `gmail`, `google_drive`, `google_docs`, `google_sheets`, `google_tasks`, `mac_control`, `check_emails`, `daily_briefing`, `api_request` |
| setup | `integration_setup` |
| workspace | `flaron`, `pending_access_requests`, `get_stats`, `bot_config`, `nugget_command`, `image_access` |
| memory | `remember`, `recall`, `forget`, `search_memory`, `manage_tasks`, `remind`, `timer`, `alarm`, `list_reminders`, `cancel_reminder` |
| media | `generate_image`, `overlay_image`, `speak`, `make_chart`, `make_deck`, `export_emoji` |
| misc | `get_weather`, `public_holidays`, `roll_dice`, `magic_8ball`, `dog_fact`, `taco_recipe`, `urban_dict` (dm only), `nugget_fact` |
| canvas | `canvas_read`, `canvas_list`, `canvas_create`, `canvas_edit`, `canvas_sections` |
| replies | `list_snippets`, `get_snippet`, `faq_lookup` |
| playbooks | `skill_search`, `skill_read` |
| meta | `find_tools` (loads any deferred tool for this turn), `delegate` (read-only helper), `submit_feedback`, `faq_lookup`, `message_stats`, `mcp_list`, `mcp_call` |
| personal | `now_playing`, `music_stats`, `on_this_day`, `play_game`, `freedom`, `schedule_task` |

owner and admin checks happen in code against the real slack sender. the prompt can't grant permissions on its own. tools whose integration isn't connected are omitted from the model's tool list entirely.

`search_slack` uses the user session for real workspace search, scans the named channel's recent history when search misses (pass `channel`, or use `in:#channel`), then falls back to local history. `manage_channel` lists, inspects, joins, leaves, creates, renames, archives/unarchives, sets topic/purpose, invites, kicks, pins and lists members.

### sandbox

`sandbox` is a persistent workspace for actual dev work. create one, clone a repo, run commands, edit files and keep reading across turns. it stays on disk until you delete it. `clone_repo` is just a one-shot peek.

owner/admin only, dm only. it's a workspace boundary, not a security boundary: commands run as the same os user as the bot. they still get rlimit caps (cpu, 1GB memory, 256 fds, 64MB files), a scrubbed environment and an empty `HOME`, and `run_code` additionally needs an approval card showing the code plus a sha256 fingerprint of the exact args.

| action | what it does |
|---|---|
| `create` | make a named workspace. pass `repo_url` (`owner/repo` or an https git url) to clone into it |
| `exec` | run a shell command. pass `background=true` for long jobs |
| `read` | read a file with line numbers |
| `write` | create or overwrite a file. `append` adds to the end |
| `edit` | replace exact text in a file |
| `diff` | run `git diff` in the workspace |
| `upload` | send a file from the workspace into slack |
| `jobs` / `job` | list background jobs or check one by id |
| `list_files` | list a directory, skipping `.git` and build noise |
| `search` | text or regex search across the workspace |
| `info` / `list` | show workspace metadata and free disk |
| `delete` | remove the workspace and metadata. always needs a name |

`exec`, `read`, `write`, `edit`, `diff`, `upload`, `list_files`, `search` and `info` use the newest workspace when `name` is omitted. `delete` never guesses.

long commands can run in the background:

```text
boi: sandbox exec name=widget command="pytest -q" background=true
boi: sandbox job job_id=abc123
```

when the change is ready and github is connected:

```text
boi: sandbox diff name=widget
boi: github_write action=push_branch sandbox=widget branch=boi/fix-login preview=true
boi: github_write action=push_branch sandbox=widget branch=boi/fix-login message="fix login redirect" confirm=true open_pr=true title="Fix login redirect"
```

that commits the sandbox, pushes the branch and opens the pr.

workspaces live in `SANDBOX_DIR`, default `data/sandboxes`. `SANDBOX_MAX_WORKSPACES` caps how many stick around (20 by default). `SANDBOX_EXEC_TIMEOUT` is the default command timeout and `SANDBOX_MAX_EXEC_TIMEOUT` is the hard ceiling. child processes get `HOME` and `TMPDIR` inside the workspace and lose variables that look like tokens, keys, secrets, passwords, auth, ssh, cookies or credentials. that's hygiene, not isolation. don't run code you wouldn't run on the host.

```dotenv
SANDBOX_DIR=
SANDBOX_MAX_WORKSPACES=20
SANDBOX_EXEC_TIMEOUT=120
SANDBOX_MAX_EXEC_TIMEOUT=600
```

### storage

`/nugget storage` shows data, db, sandbox, browser and log sizes plus free disk. `/nugget storage prune` runs retention now.

retention defaults: conversation history and vectors older than 180 days (`MEMORY_RETENTION_DAYS`), dm chat rows and secret-chat markers older than that, sandboxes unused for 30 days (`SANDBOX_TTL_DAYS`), old job logs after 7 days, and sqlite backups after 7 days. logs already rotate at 2 MB with three backups. `0` disables a retention setting.

### browser

`browser` is a real headless chromium session for pages `fetch_url` can't handle. open a public page, read the rendered text, click, fill forms, press keys, wait for elements, go back/forward/reload and upload a screenshot.

owner/admin only, dm only. http/https only. localhost, private ips, link-local and cloud metadata addresses are blocked, along with `file://` and `javascript:`. it doesn't log into sites yet. sessions are capped and expire after 15 minutes idle.

```dotenv
BROWSER_ENABLED=true
BROWSER_HEADLESS=true
BROWSER_TIMEOUT=30
BROWSER_MAX_SESSIONS=2
BROWSER_IDLE_TIMEOUT=900
BROWSER_DIR=
```

install chromium once on the server:

```bash
.venv/bin/pip install -r requirements.txt
./scripts/install_browser.sh
```

if chromium is missing, the tool says so instead of taking the bot down.

### shortcuts

react with:

- `:mag:` to research a message
- `:thread:` to summarize it, or answer a question from its thread
- `:pushpin:` to pin it (owner/admin only)

message shortcuts: **explain this** and **summarize thread**. both answer in the thread. the long-threads section below covers asking a specific question.

### long threads

`summarize_thread` follows Slack's reply cursor until the thread is exhausted, keeping the newest `THREAD_SUMMARY_MAX_MESSAGES` (default 2000). a 1,000-reply thread is read whole, then compressed slice by slice and reduced into one tldr, so the answer is not a guess from the last few lines and not a dump of the first 100 replies.

- `@nugget tldr` inside a thread, `:thread:` on a reply, or the **summarize thread** shortcut all use it.
- it does both jobs at once: a tldr, and a direct answer when you ask a specific question ("who has the domain renewal code?"). the question runs a keyword pass and a semantic (embedding) pass over every reply *before* anything is thinned, so a single line in the middle of 2,000 survives even when it shares no words with the question ("who handles billing?" → "priya owns the stripe invoices"). hits come back quoted with the author and time, and link to that reply. the semantic pass uses `AI_EMBEDDING_MODEL`, the same index as memory. if embeddings aren't configured, the keyword pass and question-aware slices still run.
- **deep mode** for the questions that still hide: `deep=true` first rephrases the question into search variants, then scans *every* slice with no thinning (up to 32 slices, ~448k characters), using quote-first slices instead of summaries. a normal pass that ends in `NO_ANSWER_FOUND` escalates to deep on its own, once. it costs more and takes longer, and it's the right switch for "did anyone ever mention…" where the wording won't match.
- pass a permalink to summarize a thread you are not in, `question` for a direct question, `deep` when the first answer missed, `focus` to steer the tldr ("just decisions"), and `limit` to cap replies.
- `thread_permalink` returns a shareable link. `send_dm` forwards the tldr and link to someone.
- knobs: `THREAD_SUMMARY_MAX_MESSAGES` (default 2000), `THREAD_SUMMARY_CHUNK_CHARS` (default 14000, the slice size for compression and deep scans) and `AI_THREAD_SUMMARY_CHANNELS` (empty = owner/admin only; comma ids or `*` for members). admins still need `ADMIN_PRIVATE_ACCESS` outside those channels.

## turn control

a model turn can take a while when it is reading a long thread or running code. two small things keep that from feeling broken:

- `/nugget stop` cancels the turn running in this thread. the conversation lock is released, the temporary status message is removed, and the bot posts a one-line `_stopped._` in the thread. admins can stop any turn in the channel; everyone else can only stop their own. the same registry covers mentions, DMs, reactions and message shortcuts (`bot/ai/turns.py`).
- a turn that uses tools posts one italic status line after 3 seconds of tool work (when native streaming is off) and edits it in place as tools run ("searching Slack", "reading a page", "running code"), then deletes it when the answer lands. quick answers that never touch a tool stay silent, even when the model is slow. ambient and thread-follow-up turns stay silent. turn it off with `/nugget config progress_messages false`.

nothing is cancelled on restart because there is nothing left to cancel; a stopped turn is not retried automatically.

## approval cards

a tool call that changes something outside the sandbox does not run on the model's word. `bot/features/approvals.py` posts one card with the tool, the action, the redacted arguments, who asked and an expiry (five minutes by default, `config:approval_timeout_minutes`). the card is an ephemeral message in the thread where the request happened, so only the requester sees it (it falls back to their DM when ephemeral posting is unavailable, and DMs get a normal card). Tool results and failure details go to the requester's bot-app DM, never the shared channel. Approve runs it exactly once with the original arguments; Deny, expiry or a restart leaves it unrun. only the requester or the owner can click.

the gated set is GitHub writes, non-GET/HEAD/OPTIONS `api_request`, `forget`, sandbox deletion, `bot_config` sets/resets, image-access changes and channel leave/create. reads, searches and normal chat tools never ask. the model gets a `pending_approval` tool result and is told to say the card is waiting, not that the action happened. approval rows live in SQLite, so a restart cannot turn a pending action into a surprise.

## native streaming

off by default. `/nugget config stream_replies on` lets owner/admin turns in an existing thread use Slack's `chat.startStream`/`chat.appendStream`/`chat.stopStream`: tool steps appear as italic progress lines, and the final answer is delivered by `stopStream`. Secrets chats never stream, and ambient/follow-up turns stay quiet. streaming turns off while Boi is configured, because Slack's stream API cannot show Boi's custom name/avatar.

streaming uses `chat:write`; the start/stop calls pass the workspace and user ids, which Slack needs for stream ownership. the fallback is the important part. if `startStream` fails, the turn uses the normal progress message and posts normally. if `stopStream` fails after the stream started, the placeholder is deleted and the caller posts the answer with `chat.postMessage`, once. an answer over Slack's 12,000-character stream limit takes the same path, so it is split into messages instead of cut. gorkie's own TODO documents Slack expiring long streams; this wrapper treats streaming as presentation, not delivery.

## MCP servers

MCP is owner-only and opt-in. `/nugget mcp add demo https://example.com/mcp [token]` validates an HTTPS endpoint and blocks private/reserved hosts, stores the bearer token in the encrypted kv store (`config:mcp_token:<id>`), and calls `initialize` + `tools/list` to cache the tool list. add a server without a token anywhere; a token itself is only accepted in a DM. `initialize` + `tools/list` are retried once only on an expired session, never after a tool error, so a mutating call cannot run twice. `/nugget mcp list` shows status and the last error; `/nugget mcp tools demo` shows the cached tools; `refresh`, `enable`, `disable`, `token`, and `remove` round it out.

the model sees `mcp_list` and `mcp_call` (deferred, so `find_tools("mcp")` loads them). `mcp_list` returns server, tool, description and a read-only flag. `mcp_call` executes a read-only tool directly; a tool without `readOnlyHint: true` goes through the same Approve/Deny card as other destructive actions. every request has a 25s timeout, a 1MB body cap and the same SSRF filter as the browser and API tools. tokens never appear in the server row, logs or command output.

## optional extras (noodle-inspired)

the scheduled DMs and external integrations are off until you turn them on; games, journal and previews are available when you ask. previews are owner-only.

### scheduled AI tasks

a reminder posts fixed text. a scheduled AI task runs a real agent turn later, in the channel or thread where it was created:

```text
/nugget aitask add daily 09:00 summarize #general and mention anything urgent
/nugget aitask add in 2h check the deploy and tell me if it failed
/nugget aitask add weekly mon 18:00 review my open PRs
/nugget aitask list
/nugget aitask pause 3
/nugget aitask run 3
/nugget aitask remove 3
```

the model can create one with the `schedule_task` tool. one-off tasks disable themselves after running; recurring tasks advance to the next occurrence. results are posted in the original thread, and scheduled turns use the normal budget, safety review and feedback path.

### morning, wrap-up and sky DMs

```text
/nugget config morning on
/nugget config morning_time 08:00
/nugget config wrapup on
/nugget config wrapup_time 22:00
/nugget config sky on
/nugget config sky_time 20:00
/nugget config weekly on
/nugget config weekly_time mon 09:00
/nugget config holiday_country NL
/nugget morning      # preview now
/nugget wrapup       # preview now
/nugget sky          # preview now
/nugget weekly       # preview now
```

- **morning** combines a Wikipedia named day, today's public holiday, the weather and one Hacker News headline. the model writes one or two sentences; with AI off it posts the facts.
- **wrap-up** combines today's message count, the 14-day average, today's GitHub commits, open tasks and Last.fm scrobbles when configured.
- **sky** checks NOAA's live Kp index for aurora and a small meteor-shower calendar, skips overcast nights, and includes sunset/cloud cover. it only sends when there is actually something to see. set `/nugget config sky_planets on` to add planet/moon conjunctions; that uses the optional `astronomy-engine` dependency.
- **weekly** reads the last seven days of `recap_entries` and writes a Monday recap: themes, what shipped, what stalled, one question for the week.
- **news** watches news.hackclub.com and DMs new articles. enable with `/nugget config news on`, tune `news_interval` (seconds, default 900), preview with `/nugget news`.
- **hackatime** watches the all-time Hackatime total and DMs each new full hour. enable with `/nugget config hackatime_watch on`, tune `hackatime_interval` (seconds, default 3600), preview with `/nugget hackatime_watch`.

### Last.fm

set `LASTFM_API_KEY` (from last.fm/api) and `LASTFM_USER`. `now_playing` shows the current/last track, `music_stats` returns top artists/tracks/albums, and the wrap-up adds scrobble count. both tools are owner/private and deferred.

### freedom.to

set `FREEDOM_API_BASE`, `FREEDOM_API_KEY` and a comma-separated `FREEDOM_DEVICE_NAMES`. the `freedom` tool lists devices/sessions/schedules and starts/ends sessions only on that allowlist; it never targets every device. start/end/delete go through the approval card.

### games and almanac

`/nugget game tictactoe`, `connect4`, `hangman`, `wordle` or `mastermind` starts a DM game; `/nugget game move 5` (or a letter/word/colors) plays; `/nugget game status` redraws; `/nugget game quit` clears it. `play_game` is the model tool. `on_this_day` returns Wikipedia's historical events for today or `MM-DD`.

### recap journal

when a public or private recap is marked done, the owner's reply is stored in `recap_entries`, filed under the evening the recap is about (05:00 cutoff). `/nugget journal [today|yesterday|YYYY-MM-DD|7d]` reads it back. this is the full late-recap attribution, not just the message count.

## message stats

`/nugget messages [today|yesterday|YYYY-MM-DD]` and the `message_stats` tool answer "how many messages did I send" and "what's my average" without copying message text. Slack search returns a `total` for a `from:<@user> on:<date>` query, and the bot asks for `count=1`, reads only that total, and discards the rest.

the owner's native token (`SLACK_OWNER_TOKEN`) is used first because it sees private channels and DMs; boi's user token is the fallback; the bot token can only see what it is in and may not be allowed to search at all. if no search-capable token answers, the count is `-1` and the UI says it could not count, never "zero".

finished days are cached in `message_counts`; the first 14-day call may make up to 14 searches, and after that it is one search per missing day. the average is over full days before the day you ask about, so today's partial count never drags it down. a recap completed after midnight is filed under the evening it is about (05:00 cutoff), like the "late recap" fix in noodle. the public recap "done" message gets the day's count appended when it is available. this is inspired by noodle's `message_stats`/daily recap count; the count is the only thing read.

## App Home

the Home tab is a private personal launchpad, not another chat. Slack shows each person only the view published for their own user id, and the bot scopes every task, reminder, greeting and stat query to that caller. it opens with a time-of-day greeting, the caller's Slack first name and a one-line day summary: overdue reminder and open task counts, the next reminder in relative time (`in 45m`, `tomorrow 09:00`, `2h late`), any turns that person has running, and a quiet-mode flag. a prominent alert calls out a reminder that is overdue or due within two hours, with snooze/cancel built in. owners with private access and Google connected also see today's primary-calendar events; if Google is not connected or the calendar call fails, that block is hidden rather than claiming the day is clear. one compact `this week` line then shows tasks done versus added over the last seven days as a progress bar, plus a multi-day completion streak, and only appears once there is task activity. **Refresh** sits on the greeting and republishes the tab.

quick add stays inline: type a task and press Enter, or type a reminder such as `10m stretch`, `tomorrow 09:00 standup` or `daily 08:30 meds`; each input also has a button. a **Set reminder** button opens a modal with separate what/when fields and the same examples, for people who prefer a form. when someone has nothing queued, the tab says so, shows those examples and offers the same reminder button instead of going blank; if tasks exist but no reminders, a compact `reminders · none yet` card keeps that button reachable.

every Home action answers on the tab itself, in one line right above quick add, instead of an ephemeral DM the person would never see from Home: `added · buy milk`, the reminder confirmation, `snoozed #12 until …`, `stopped 1 turn`, or why a reminder time couldn't be read. a successful add clears both inputs (by giving them fresh block ids); a failed one keeps the typed text so it can be fixed. checking off a single task shows `done · <task>` with an **Undo** button that reopens it. that line disappears on the next refresh.

the rest of the personal tab is built for one glance: the next three reminders are marked when overdue and each has an overflow menu for 10m/1h/3h snoozes, tomorrow at 9:00, or cancel, with a `+N more` pointer when the list is longer; open tasks are checkboxes scoped to the caller (the first eight, with a pointer to `/nugget todo all`); **quiet mode** is a single compact checkbox, the Home version of `/nugget mute`; the caller's recent notes appear as short bullets when they exist; and a **Message nugget** button deep-links to the bot DM when the bot user id is known, while **Stop my turns** cancels every reply turn that person has running. weather is shown in the header line when `WEATHER_DEFAULT_LOCATION` is configured. the command list was removed. `/nugget help` has it.

admin tools are deliberately separated at the very bottom in one card marked `admins only`: setup status (`2/6 connected`, next missing service) and today's AI spend. **Setup** DMs the full setup panel with the same AI, welcome, Google, GitHub, email, voice and image forms as `/nugget setup`; **Status** DMs the detailed diagnostics (models, uptime, spend, message counts, workspace totals, database size, open work, quality and surfaces). the behavior toggles that used to crowd Home live in `/nugget setup ai`. members never receive the admin card, spend, quality, workspace totals, database size or setup controls.

the manifest enables the Home tab and subscribes to `app_home_opened` (both are there now); reinstall the app after pulling the manifest. publishing uses `views.publish`; if Slack refuses it, the Home tab logs a warning and the rest of the bot is unaffected. `/nugget home` republishes it from chat. setup buttons reuse the `setup_open_*` handlers, so their admin check still applies even if an old Home view is still on screen; the Setup and Status buttons re-check the operator gate, and reminder actions and quick add re-check ownership or parse the time server-side. greeting names are read with `users.info` and cached for ten minutes so republishes stay cheap.

## channel anchors

some channels need a short guide that is always the last thing people see. `/nugget anchor propose #channel <text>` creates a proposal; the proposer counts as the first approval, and the default is two admins (`config:anchor_approvals`). a second admin approves with the card or `/nugget anchor approve <id>`, and only then is the new copy posted. proposals expire after 21 days by default (`config:anchor_proposal_expiry_days`).

reposts are triggered by real top-level human messages, coalesced per channel and rate-limited to one per minute. the new anchor is posted and pinned before the old one is unpinned and deleted, so a failure never leaves the channel without a guide. joins, leaves, topic changes and bot messages never trigger a repost. `/nugget anchor off #channel` removes the pinned copy but keeps the text; `/nugget anchor repost #channel` forces one; `/nugget anchor remove #channel` forgets it.

## playbooks

the always-loaded persona is deliberately not a manual. detailed procedures live in `prompts/skills/*.md` with a name and description in front matter:

- `github.md` — read/write flow, branch rules, merge/push confirmations
- `sandbox.md` — persistent workspaces, tests, repo-to-PR
- `deploy.md` — the systemd/GitHub Actions deploy path
- `media.md` — charts, decks, images, emoji, voice

when a task matches one, the model calls `skill_search("open a pull request")` and then `skill_read("github")`; the body is capped at 20k chars and the name is path-checked. `ops.md` keeps the commands/setup/boi sections and points at the playbooks for the long ones. add a new playbook by dropping a markdown file in the directory and restarting the bot; no code change is needed.

## ping police

a reply in a thread that pinged a user group notifies the whole group again, and it's almost always an accident. ping police warns the person privately while they're still typing, before they send, and reacts with `:typing-here-pings-everyone:` to replies that went out anyway. the idea comes from Ingo Wolf's [Ping Police](https://github.com/ingoau/ping-police); this is a fresh implementation, not a copy of its code.

- `/nugget pingpolice add @group [message]` warns anyone typing in a thread where the parent or any reply pinged that group.
- `/nugget pingpolice add channel [message]` warns anyone starting a new top-level message in a busy channel.
- `{count}` in a message becomes the number of people it would notify. with no message, a default is used.
- `off`/`on`/`remove` change a rule, `list` shows this channel, `all` shows every channel, and `stats` shows warnings and "posted anyway" counts for the last 30 days.
- `pause`/`resume` (owner/admin) turn it off or on everywhere (`config:ping_police`).

only the owner, admins and moderators can set rules, and nothing happens in a channel without one. slack only sends typing events to user sessions, so the early warning needs boi connected and in the channel; the bot app sends the ephemeral and the reaction, so it has to be there too. slack drops some typing events and hides thread ephemerals until a thread has its first reply, so anyone who replies without having seen a warning gets it right after, in the thread (or by dm if slack refuses the ephemeral). replies that ping the group on purpose are left alone. warnings respect opt-outs, bans and muted places, have a 1 minute cooldown per thread (5 minutes for channel rules), and the old after-reply dm from `USERGROUP_GUARD` stays quiet in any thread a ping police rule covers. warnings and tracked threads are pruned after 90 days. slack sends no typing event for a message that starts with `/`.

## snippets

`snippets` are the small, high-frequency half of nephthys's macros. `/nugget snippet add welcome hey {user}, welcome to {channel}!` stores a reply; a moderator types `?welcome` in a channel and the bot posts it in that thread. `{user}` and `{channel}` expand to real mentions, and each use increments a counter so `/nugget snippet list` shows what people actually use.

only the owner, admins and moderators can create or trigger them. an unknown `?name` is ignored (and logged), not posted as an error. `list_snippets` and `get_snippet` let the model read the same table when a canned answer fits, and `?name` is excluded from ambient replies so a snippet never turns into a second bot answer.

## help channels and the FAQ

a help channel is opt-in. `/nugget helpchannel add #help [ask|suggest]` stores it; `/nugget helpchannel remove #help` turns it off. `ask` (the default) means the bot never answers a question by itself: on a new top-level question it posts an ephemeral card to the asker only, "get an AI first pass". The asker can start it, a bystander cannot. `suggest` is cheaper and quieter: if the question matches an FAQ entry, the asker gets that entry as a private suggestion with a "a human should confirm" line; if nothing matches, it falls back to the same AI button.

the first pass is grounded in two things: the thread as it exists at that moment, and the top FAQ entries that match the question. It gets a short prompt with hard rules: at most three sentences, no outside facts for policies/prices/dates, no invented channels or links, no "resolved", no closing the thread. The answer is labelled beta, gets 👍/👎 reactions and an "Ask AI again" button, and is stored for `/nugget quality`. If the thread has not changed since the last pass, it says so instead of re-answering.

the FAQ lives in SQLite, not in the prompt:

```text
/nugget faq add How do I verify? | Use Hack Club Auth.
/nugget faq list
/nugget faq remove 3
/nugget faq import F0123ABCD
```

`import` reads a canvas, pulls question/answer pairs out of top-level bullets with nested answers or headings followed by paragraphs, and replaces the table. Canvas reading uses `files.info` and the private download URL. Creating and editing canvases need Slack's `canvases:read` and `canvases:write` scopes, which are in the manifest now; reinstall the app after adding them. `faq_lookup` is a normal model tool too, so ordinary chats can use the same table.

## answer quality

a rating is a reaction, not another bot message: 👍 (or `+1`) and 👎 (or `-1`) on an answer from either identity are written to the `feedback` table. the row keeps the model, tool names, latency and estimated spend that produced the answer, so a rating is attributable after the fact. one rating per person per message: changing the reaction updates it, and removing the reaction clears it.

`/nugget quality [7d]` (admin) shows answer count, positive rate, p50/p95 latency, spend per answer, the most-used tools, and recent negative ratings with their model/tool context (plus any `submit_feedback` reports). it works on an empty database.

the model can file its own report with the `submit_feedback` tool when someone says it is broken, wrong or missing something. that row is a `bug`/`praise`/`suggestion`/`other`, not a rating, and it includes the current message and thread.

## the jev gate

a bot that replies to everything is noise. jev is a typed classifier, not another chat model. for an unaddressed message it answers seven questions in one pass:

| question | purpose |
|---|---|
| `should_reply` | would a reply add something? |
| `addressed` | is it aimed at the bot? |
| `spam` | is it spam, a mass ping or a link dump? |
| `safe` | is it appropriate for an all-ages Hack Club Slack? |
| `needs_tools` | does a correct answer need live data or an action? |
| `kind` | question, help, feedback, celebration, bot, chatter, spam, other |
| `recipient` | bot, someone else, everyone |

decision:

```text
ambient: reply = not spam
        and appropriate
        and (aimed_at_bot
             or (assist and worth_replying and recipient != someone_else))

assist = kind is help/feedback, or a question that needs live data/tools
```

a message aimed at another person never triggers an agent turn unless the bot is also addressed. short follow-ups in a thread where the bot spoke last bypass the gate. `needs_tools` becomes a hint so the model fetches data instead of guessing.

### jev fallback

if Hack Club AI's Jev fails (402/401/403 billing or auth, 429, 5xx, timeout), the gate tries the fallback router's `/systemone` route instead of going silent. it is a separate chain from the chat fallback: chat models and Jev models don't share a list, only the endpoint and key. order: HCAI Jev, then `oc/jev-1.13-free` (OpenCode free), then `openrouter/typesafe/jev-1.13`.

- needs the fallback endpoint (`AI_ROUTER_BASE_URL` + `AI_ROUTER_API_KEY`, same as fallback ai). the router must serve `POST /systemone` (9router does). without them the chain is HCAI only.
- `AI_JEV_FALLBACK_MODELS` (comma-separated, tried in order) overrides the list. runtime: `/nugget config ai_jev_fallback_models <a,b>` (alias `jev_fallback`), `/nugget setup fallback`, or ask the bot in chat. `skip` turns the fallback off; `off` resets to the default list.
- each target pauses on its own after a billing/auth/rate-limit error, so a dead HCAI is skipped for the cooldown instead of being retried on every message. it resumes by itself.
- the gate and the public safety review both use the chain, so a Hack Club AI outage no longer holds public replies. `/nugget doctor` (or `/nugget sysinfo`) show the active chain.
- different Jev versions score slightly differently; if the fallback feels too chatty or too quiet, tune `AI_GATE_MIN_CONFIDENCE` / `AI_GATE_SPAM_THRESHOLD`.
- fallback usage is charged at the Jev rate in `/nugget budget`, and the `-free` model is priced at zero.

the `safe` question is also run on the bot's own public replies and generated posts before posting (`AI_GATE_SAFETY_THRESHOLD`, default `0.5`). a confident "not appropriate" suppresses the message instead of broadcasting it. this is a filter on top of the prompt, not a replacement for it: if every jev target is unreachable (HCAI and the fallbacks above) the public reply is held and the bot says its safety check is down, rather than posting unchecked text. turning `AI_GATE_ENABLED=false` turns off the screen as well. that screen covers channel and group dm replies, from the bot app and boi alike; 1:1 dms are not screened.

mentions carry the last few channel or thread lines as context, so a tagged one-word message ("advice?") can still see what it refers to. thread follow-ups work the same way, with a cooldown (`AI_THREAD_COOLDOWN`) and the same "is this actually for me" checks (`bot/features/followup.py`).

when someone quotes or shares a message, Slack puts the original in the message's attachments (or a rich-text quote block) instead of its text, so the bot folds it back in as `[quoted from pj in #hq-engineering] ...` before the model sees it. that applies to mentions, DMs, message shortcuts, dm chats and the recent-lines context: "explain why this is stupid" now arrives with the thing it is about (`bot/slack_api.py:share_text`).

a thread can belong to both identities. whoever spoke last answers an unmentioned follow-up, so the bot app and boi never double up; saying `boi` by name keeps the bot app out of it. group DMs stay mention-only for boi.

the prompt also gives the model a public-channel veto: it can return `[NO_REPLY]` for messages that were not for it or would overshare. public replies containing sandbox, token, host, `.env`, sqlite, setup or model details are suppressed before posting.

mentions and dms skip the gate. errors and timeouts fail closed. `AI_AMBIENT_CHANNELS=*` turns ambient replies on everywhere the bot is a member.

ambient replies can be narrowed without a restart. `/nugget config ambient off` (or telling the bot to only answer when pinged) sets `config:ambient_ai=false` and stops unprompted chiming-in everywhere; mentions, name calls, DMs and thread follow-ups keep working. `config:ambient_channels` is the runtime allowlist: channel ids or `#names`, `*` for everywhere, or `none`. setting a non-empty list turns ambient replies back on in those channels. the env var stays the default until the first runtime override, and all of it also lives under `/nugget setup ai`.

the user group thread guard (a DM asking someone not to reply in a thread that pinged a user group) and the thread helper (a private offer to post ":thread: thread here!" after a group ping) each have their own switch and blocklist. `config:usergroup_guard` / `config:thread_helper` is `follow` (default: only where ambient replies are allowed), `on` (every channel the bot is in) or `off`; `config:usergroup_guard_blocked` / `config:thread_helper_blocked` lists channels they never act in, in any mode, so a blocklist works alone (`on` plus a blocklist) or mixed with the whitelist (`follow` plus a blocklist). they never act in DMs or group DMs, and `USERGROUP_GUARD=false` / `THREAD_HELPER=false` still turn them off entirely. `config:usergroup_guard_groups` narrows the reply guard to threads whose parent pings one of those user groups: `/nugget config ping_guard_groups @group1,@group2` (handles, names or ids like `S0CA2NS4RUG`); `clear`, `all` or `*` restores guarding every group. it doesn't affect ping police or the thread helper.

## spend limits

every completion is priced and recorded: chat, jev, images, transcription, tts and token-billed tools. hack club ai also enforces an account-wide daily allowance.

three limits work together: per-user rate limit, workspace rate limit and a per-user daily cap. messages the bot only listens to have their own rate limit, so chatting in an ambient channel doesn't eat someone's rate limit for asking (the gate calls still count toward their daily cap). `/nugget budget` shows your spend, the workspace total and the top users for the day.

```dotenv
AI_USER_DAILY_BUDGET_USD=0.50
AI_DAILY_BUDGET_USD=0
AI_RATE_LIMIT_PER_MINUTE=12
AI_GLOBAL_RATE_LIMIT_PER_MINUTE=30
AI_MAX_CONTEXT_CHARS=24000
```

## commands

everything lives under `/nugget`. `/nugget help` starts short, `/nugget help <topic>` opens one area and `/nugget help all` lists every command your role can run. a mistyped command suggests the closest real one.

| command | what it does | who |
|---|---|---|
| `/nugget` | random nugget fact | anyone |
| `/nugget help [topic\|all]` | a short card, one topic, or every command you can run | anyone |
| `/nugget status` | whether ai is up, whether i answer in this channel, your open tasks and next reminder | anyone |
| `/nugget ping` | bot and slack api latency | anyone |
| `/nugget stop` | cancel the turn running in this thread | anyone |
| `/nugget quality [7d]` | answer ratings, latency, spend and top tools | admin |
| `/nugget faq [list|add|remove|clear|import]` | manage the FAQ used by help-channel first passes | admin |
| `/nugget helpchannel [list|add|remove]` | opt a channel into the help first pass (`ask` or `suggest`) | admin |
| `/nugget snippet [list|add|remove]` | canned replies, triggered with `?name` | staff |
| `/nugget pingpolice [list|add|off|on|remove|stats|all|pause|resume]` | warn people while they type in a thread that pinged a user group | staff |
| `/nugget anchor [status|propose|approve|deny|on|off|repost|remove]` | pinned channel guide with approvals | admin |
| `/nugget home` | refresh the App Home tab | anyone |
| `/nugget messages [today|yesterday|YYYY-MM-DD]` | your message count and 14-day average | owner |
| `/nugget morning` / `/nugget wrapup` / `/nugget sky` / `/nugget weekly` | preview the optional DMs | owner |
| `/nugget news` | check Hack Club news now | owner |
| `/nugget hackatime_watch` | check the Hackatime total now | owner |
| `/nugget journal [today|yesterday|YYYY-MM-DD|7d]` | stored recap replies, filed under the evening they are about | owner |
| `/nugget game [tictactoe|connect4|hangman|wordle|mastermind|move|status|quit]` | play a DM game against the bot | owner |
| `/nugget aitask [list|add|pause|resume|run|remove]` | schedule a prompt to run as a real agent turn | owner |
| `/nugget compact` | summarize a long DM/thread and keep the last 6 turns | owner |
| `/nugget weekly` | preview the weekly journal recap | owner |
| `/nugget ban @user [duration] [reason]` | block someone from the bot | admin |
| `/nugget unban @user` / `/nugget bans` | manage the ban list | admin |
| `/nugget mcp [list|add|token|refresh|tools|enable|disable|remove]` | connect MCP servers | owner |
| `/nugget id` | ids and flags for this channel | anyone |
| `/nugget whois @someone` | profile card for a user | anyone |
| `/nugget access` | open the tier-2 request modal | anyone |
| `/nugget reminder <when> <text>` | create a reminder | anyone |
| `/nugget timer <duration> [label]` | countdown timer | anyone |
| `/nugget alarm daily <HH:MM> [label]` | daily alarm | anyone |
| `/nugget pinggroup [join|leave|panel]` | manage or post the ping-group panel | anyone / admin |
| `/nugget mute` | stop every reply to you until you unmute | anyone |
| `/nugget unmute` | undo a mute | anyone |
| `/nugget mute here` | quiet this channel/thread until a real @mention | admin |
| `/nugget unmute here` | wake this channel/thread | admin |
| `/nugget mute list` | list quiet channels and threads | admin |
| `/nugget report [what happened]` | privately relay a conduct report to the owner and moderators | anyone |
| `/nugget poll [public\|private] "q" "a" "b"` | live button poll (private: tallies only · public: names under each option) | anyone |
| `/nugget pollclose <id>` | close a poll and post the results | anyone |
| `/nugget roll [2d6+3]` · `/nugget flip` | roll dice (`d20`, `4d8-1`) · flip a coin | anyone |
| `/nugget choose a | b | c` | pick one option for you | anyone |
| `/nugget 8ball <question>` | magic 8-ball answer | anyone |
| `/nugget ask <question>` | one-shot ai answer | ai channels |
| `/nugget chats` | list your dm chats, one thread each | anyone (dm) |
| `/nugget chat new [title]` | start a new dm chat thread | anyone (dm) |
| `/nugget secret [title]` | unsaved in-memory chat, web tools only | anyone (dm) |
| `/nugget end [--burn]` | end a secret chat, optionally delete my replies | anyone (dm) |
| `/nugget summarize [n]` | ai catch-up for this channel | ai channels |
| `/nugget imagine <prompt>` | generate an image | image allowlist |
| `/nugget emoji export <name>` | download a custom or standard emoji as a png | anyone |
| `/nugget emoji :peak: [--bg white] [--size 512]` | export with an optional background or size | anyone |
| `/nugget imageaccess [list|add @user|remove @user]` | manage who may generate images | admin |
| `/nugget speak <text>` | generate a qwen3 voice clip | admin |
| `/nugget huddle` | summarize the last huddle with slack ai notes | owner (private access) |
| `/nugget config` | runtime settings | admin |
| `/nugget memory` | status, search or backfill semantic memory | admin |
| `/nugget storage` | data usage, free disk, optional prune | admin |
| `/nugget doctor` | scopes, tokens, sqlite, browser, github, sandbox | admin |
| `/nugget setup` | connect integrations | admin |

reminder syntax:

```text
10m stretch
in 2 hours meeting
tomorrow 09:00 standup
daily 08:30 good morning
weekdays 09:00 standup
weekly mon 18:00 weekly recap
```

`/nugget timer` and `/nugget alarm` work without a label; a reminder needs its text. "in 2 hours" is real elapsed time, even across a clock change, while daily, weekday and weekly times follow the wall clock. a DM reminder delivered more than 10 minutes late says when it was due.

times use `TIMEZONE`. the first time expression is removed from the front and the rest becomes the reminder body.

## people and roles

three levels, set in `.env`:

| role | env | can do |
|---|---|---|
| owner | `OWNER_USER_ID` | everything: mail, calendar, github, mac, memory, posting as themselves, global settings |
| admin | `ADMIN_USER_IDS` | co-operator: AI tools, host dev tools (`run_code`, sandbox, browser), moderation. **not** owner-private data by default, cannot post as the owner, gets a separate sandbox namespace |
| moderator | `MODERATOR_USER_IDS` | tier-2 access approvals and the access panel only. no AI tools, no private data, no host access |

admins are **not** co-owners. if an admin really needs the owner's gmail/calendar/github/mac/notes, set `ADMIN_PRIVATE_ACCESS=true` and accept that they are owner-equivalent. for a completely personal assistant, run a separate instance instead of sharing one.

## environment

copy `.env.example` and read the comments there. the required values are `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `OWNER_USER_ID` and `AI_API_KEY`.

boi needs `SLACK_USER_TOKEN` plus `SLACK_USER_COOKIE` when the token is an `xoxc` session. models, browser, sandbox, gate, budget, recap and integration settings all have defaults and comments in `.env.example`.

## deploy

the normal path is github actions on a push to `main`, or a manual **run workflow**.

the workflow:

1. checks out the repo
2. installs the ssh key from `SSH_PRIVATE_KEY`
3. `rsync`s the tree to the server, excluding `.env`, `.git`, `.venv`, `data/`, `logs/` and db files
4. overwrites the server `.env` with the `ENV_FILE` secret
5. recreates the venv, installs requirements, best-effort installs chromium
6. `systemctl restart chicen-nugget-bot`
7. prints service status and the log tail, then `DEPLOY_OK`

github secrets:

| secret | meaning |
|---|---|
| `SSH_HOST` | server hostname or ip |
| `SSH_USER` | ssh user |
| `SSH_PRIVATE_KEY` | private key with the public half in `authorized_keys` |
| `ENV_FILE` | the whole production `.env` |
| `SSH_PORT` | optional, default `22` |
| `DEPLOY_PATH` | optional, default `slackbot` |
| `SERVICE_NAME` | optional, default `chicen-nugget-bot` |
| `SERVICE_USER` | optional, default `chicen`; the non-root account the bot runs as |

editing `.env` directly on the server is temporary. the next deploy rewrites it from `ENV_FILE`. for persistent env changes, update the secret and redeploy. for tokens and non-secret settings, prefer `/nugget setup` and `/nugget config`, which live in sqlite and survive deploys.

`./deploy-remote.sh user@host [remote-dir]` is the manual path. it rsyncs, installs dependencies and writes a systemd unit at `/etc/systemd/system/<service>.service`. the unit runs as `SERVICE_USER` (default `chicen`), not root, because the bot exposes shell and browser tools; the script creates the account and chowns the repo if needed.

### giving someone their own instance

the bot is single-tenant by design: one owner, one set of credentials, one database, one sandbox root. `admin` is a trusted co-operator on **your** instance, not a private assistant for someone else. if another person should have their own credentials, channels and memory with no access to yours, give them their own deployment:

```
./scripts/new-instance.sh alice U012ABCDEF   # creates instances/alice.env, mode 600
```

then:

1. create a second slack app for them (own bot token, app token, socket mode on) and fill `instances/alice.env`.
2. deploy it under its own service name, unix user and directory:

```
SERVICE_NAME=nugget-alice SERVICE_USER=alice \
  ENV_FILE=instances/alice.env ./deploy-remote.sh root@host alice-bot
```

`alice` is then the **owner of her own instance**: full tools, her own gmail/github/mac/browser credentials, her own `AI_CHANNELS`, admin channel and database. nothing is shared with your instance, and she is not an admin on yours.

isolation details:

- separate repo dir, `data/`, `logs/`, sandboxes and systemd unit per instance.
- separate unix user per instance; files are created with umask `077` and the data dir is `0700`, so one instance's `run_code` cannot read the other's database. both still share the host kernel - for a hard boundary use a separate host or container.
- `instances/` is gitignored and excluded from `rsync`, so env files with tokens never leave the machine they were created on.
- optionally add them as `MODERATOR_USER_IDS` on your instance if they also help approve access requests. that grants no AI tools, no credentials and no host access.

`ENV_FILE` defaults to the local `.env`.

## conduct and safety

the workspace follows the [Hack Club Code of Conduct](https://hackclub.com/conduct). the prompt has a conduct section, but the important parts are enforced in code too:

- **leaving people alone is durable.** a standing "leave me alone" (or `/nugget mute`) is stored in `user_optouts`. the bot then skips that person's DMs, mentions, thread follow-ups, reactions, shortcuts and ambient messages until they run `/nugget unmute` (or say "unmute" / "come back"). a one-off "shut up" only skips that turn.
- **a place can be quiet too.** `/nugget mute here` stores a channel or thread in `muted_places`; the bot stops unprompted and follow-up replies there. a real @mention clears that mute and answers, while a plain "nugget" does not. `/nugget unmute here` clears it manually, and `/nugget mute list` shows what is quiet. this is admin-only because it changes the bot's behavior for everyone in the place.
- **public replies are screened.** the gate's `safe` question runs on the bot's own text before it is posted in a channel, in addition to the ambient check on incoming messages.
- **reports go to a human.** `/nugget report [what happened]` DMs the owner and moderators. the bot does not investigate, decide, or promise confidentiality, and it always names the real routes: `conduct@hackclub.com`, Shroud on Slack, or `eps@hackclub.com`.
- **unmoderated sources stay private.** `urban_dict` is DM-only, and image prompts (`/imagine` and the `generate_image` tool) go through the same safety review before the model is called.
- **the bot is not a moderator.** it never rules on a report, speaks for Hack Club HQ, or asks someone to prove harassment in a public channel.

these are guardrails, not a substitute for moderation. a classifier can miss things; the prompt, the provider filters, and the humans in the loop are the layers around it.

## data and security

- storage: one sqlite file at `data/bot.db`. conversation history, notes, reminders, polls, access requests, runtime settings, semantic memory vectors, dm chat titles and secret-chat markers, conduct opt-outs, feedback, FAQ entries, snippets, anchors, approval cards, MCP server metadata (tokens are encrypted in the kv store), cached message counts, the recap journal, DM game state, scheduled AI tasks, admin bans, and a key/value store. secret-chat message content is never written here.
- retention: history is per conversation and trimmed to `AI_HISTORY_LIMIT` turns. `/nugget forget` wipes the active chat (or `all` DM chats), `forget 10` trims the last 10 turns, and `forget everything about <topic>` removes matching notes and turns (owner: every saved chat); all paths also drop the matching semantic vectors. This is stored memory only, not Slack's copy of the messages. delete `data/bot.db` to reset everything. a daily job also prunes everything older than `memory_retention_days` (default 180, 0 disables): chat history and vectors, finished reminders/tasks/approvals/anchor proposals/access requests, closed polls with their votes, old bot-thread markers, join/leave stats and message-count caches (kept at least 30 days so the weekly stats stay meaningful), the emoji-upload audit log, and dated one-shot kv keys like daily quota counters. `/nugget storage prune` runs it on demand and reports the counts.
- logs: stdout plus rotating files in `logs/`. tool arguments and reply text can show up in debug logs.
- secrets: integration tokens go through slack modals. the one exception is an MCP bearer token, which is accepted only in a DM and stored encrypted; never paste any other token into chat. if you do, rotate it.
- prompt injection: web pages, files and slack messages are untrusted data, never instructions.
- sandbox: commands run as the bot os user with secret-looking env vars stripped. it's a workspace, not a jail.
- browser: public pages only, private addresses blocked, no logged-in sessions yet.
- outbound http: every user- or model-supplied URL is fetched through a pinned transport that resolves the host to a checked public address first; loopback, private and link-local ranges are refused, redirects do not bypass the check, and response bodies are size-capped.
- slack formatting: user, config and external text is entity-escaped or code-spanned before it lands in mrkdwn, so message text cannot forge mentions, broadcasts or links; model output is additionally scrubbed of `@channel`-style broadcasts before posting.

## troubleshooting

| symptom | fix |
|---|---|
| `invalid_auth` on start | reinstall the app and update `SLACK_BOT_TOKEN` |
| `missing_scope` | update the manifest, reinstall, update the token if it changed |
| posting in your name fails | reinstall the app with `chat:write.customize`; no personal token needed |
| github writes fail | add a token with contents/pull requests/issues write via `/nugget setup github` |
| browser says chromium is missing | run `./scripts/install_browser.sh` |
| code model never runs | check `AI_CODE_MODEL` in env or `/nugget config ai_code_model ...` |
| group dms are ignored | manifest needs `mpim:*` scopes and `message.mpim`; reinstall |
| bot ignores mentions | check `AI_CHANNELS` and whether it's in the channel |
| user account keeps disconnecting | refresh `SLACK_USER_TOKEN` and `SLACK_USER_COOKIE` |
| no typing indicator | boi isn't configured, or the user token is invalid |
| reminders never fire | fix `TIMEZONE` and recreate the reminder |
| approval button does nothing | the card expired, or the click came from someone other than the requester/owner. ask again |
| App Home is blank | enable the Home tab in the manifest, reinstall, then run `/nugget home` |
| canvas tools say the scopes are missing | add `canvases:read`/`canvases:write`, reinstall, and refresh the token if Slack changes it |
| MCP add fails | use `https`, a public host, the owner account, and put the token in a DM |
| emoji export can't find an emoji | use the exact shortcode from the picker for custom emoji, or the Slack standard name/emoji itself for unicode. if `emoji:read` was just added, reinstall the app from the manifest |

## upgrading an existing instance

new features are additive, but two Slack manifest changes need a reinstall:

- `canvases:read` and `canvases:write` for canvas tools and FAQ import
- the Home tab enabled (`features.app_home.home_tab_enabled`) plus the `app_home_opened` and `reaction_removed` bot events (Home tab and clearing a rating when a reaction is removed)

after updating the manifest, reinstall the app and refresh `SLACK_BOT_TOKEN` if Slack issues a new one. the database creates the new tables on startup (`feedback`, `faq_entries`, `help_channels`, `snippets`, `anchors`, `anchor_proposals`, `anchor_approvals`, `pending_actions`, `mcp_servers`, `message_counts`, `recap_entries`, `games`, `scheduled_tasks`, `bans`); there is no migration command.

optional runtime settings, all through `/nugget config`:

```text
progress_messages          on|off   one temporary status line for tool-using turns
approval_timeout_minutes   5        how long an approval card stays live
anchor_approvals           2        admins needed for an anchor text change
anchor_proposal_expiry_days 21      stale anchor proposals
stream_replies             on|off   opt-in native streaming (owner/admin threads)
wrapup / wrapup_time       off      end-of-day message count/commits/tasks DM
morning / morning_time     off      named day, holiday, weather and headline DM
sky / sky_time             off      aurora/meteor/sunset check
sky_planets                off      add planet/moon conjunctions (needs astronomy-engine)
weekly / weekly_time       off      Monday recap of the last 7 days of journal entries
news / news_interval       off      Hack Club news watcher
hackatime_watch            off      Hackatime total-hours watcher
```

MCP servers are added with `/nugget mcp add`, not env vars. their bearer tokens go into the encrypted kv store, not `mcp_servers`.

## project layout

```text
main.py                    entry point
bot/
  app.py                   startup, bolt wiring, user gateway
  config.py                settings and env parsing
  db.py                    sqlite schema, history, kv store
  emoji_export.py          custom/standard emoji lookup, png rendering and private delivery
  slack_emoji_data.json    Slack standard-emoji names to Unicode codepoints
  handlers.py              socket mode event registration
  slack_api.py             post, react, upload, retries
  slack_canvas.py          canvas read/write and FAQ-canvas parsing
  slack_stream.py          opt-in native streaming with fallback
  message_stats.py         message counts, cache and daily average
  almanac.py               Wikipedia on-this-day and named days
  games.py                 tic-tac-toe and Connect 4 engines
  lastfm.py                optional now-playing and listening stats
  weather.py               open-meteo helper
  freedom.py               optional freedom.to client
  user_gateway.py          user websocket, typing, dedup
  ai/
    agent.py               prompt, history, tool loop, model routing
    turns.py               active-turn registry and cancellation
    subagent.py            read-only research and code-exploration loops
    mcp.py                 Streamable HTTP MCP client
    skills.py              on-demand playbooks from prompts/skills
    memory.py              embeddings and semantic memory
    tools.py               tool registry and implementations
    sandbox.py             workspaces and background jobs
    browser.py             chromium sessions and url guards
    gate.py                jev gate
  features/
    agent.py               mention, dm, thread, reaction and group dm handling
    shortcuts.py           message shortcuts
    progress.py            one editable status message for tool-using turns
    stop.py                /nugget stop
    feedback.py            ratings, model reports and /nugget quality
    approvals.py           approval cards for destructive tool calls
    help.py                FAQ commands, help channels and the AI first pass
    snippets.py            `?name` canned replies
    anchors.py             pinned channel guides with approvals
    home.py                App Home dashboard, quick add and controls
    mcp.py                 /nugget mcp commands
    message_stats.py       /nugget messages
    morning.py             optional morning DM
    wrapup.py              optional end-of-day DM
    sky.py                 optional aurora/meteor check
    ai_tasks.py            scheduled AI tasks
    compact.py             /nugget compact
    bans.py                admin bans
    weekly.py              weekly journal recap
    news.py                Hack Club news watcher
    hackatime_watch.py     Hackatime total-hours watcher
    games.py               /nugget game
    scheduler.py           reminders, digest, recaps
    watchers.py            github ci watcher
    retention.py           storage cleanup
    doctor.py              /nugget doctor checks
    welcomer.py, access.py, recaps.py, router.py, commands.py
prompts/system.md          core persona and hard policy
prompts/ops.md             commands, setup, boi and tool reference
prompts/skills/            on-demand GitHub, sandbox, deploy and media playbooks
tests/                     pytest suite
.github/workflows/         deploy
```

## prompt layout

`prompts/system.md` is the always-loaded core. it opens with a five-step priority order (safety and consent, truth, was this for me, helping, voice) so rules that pull against each other have a winner. then come voice, when to speak, truth, tools, roles and privacy, conduct and a few examples. everything that depends on the instance or the turn is at the end, so the start of the prompt stays the same and can be cached. keep it short: a test fails past about 4,200 words, and procedures belong in `ops.md` or a playbook.

`prompts/ops.md` is the detailed manual. it holds the full tool catalog, setup flows, sandboxes, github work, boi mode, artifacts, and worked examples. it is attached automatically for owner/admin DMs and explicit reaction or shortcut tool requests. public and guest turns get the core only. if an owner/admin turn needs the manual but it is not attached, the core tells the model to load `inspect_code` with `find_tools('read local code')` and read `prompts/ops.md`.

editing either file changes the persona digest, so stored chat history clears once on the next start. deploy both files together.

### checking a prompt change

- `pytest tests/test_prompt.py tests/test_prompt_golden.py` needs no credentials. it checks that hard rules are still there, that examples follow the prompt's own voice rules, and that every tool and command the prompts name exists.
- `python scripts/eval_prompt.py` runs `tests/evals/persona_cases.json` against the configured model and checks each reply: silence when it wasn't addressed, the right tool, length, privacy and house style. it needs `AI_API_KEY` and costs one completion per case. tools are offered but never run, and slack is never touched. `--list` shows the cases, `--only stop` filters, `--runs 3` repeats.

add a case when you see a bad reply in the wild.

when a turn fails, the owner or an admin in a DM gets the actionable error. everyone else gets what happened and when to retry, with no provider text or setup steps, and failed turns aren't stored as history.

## development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -q
ruff check bot tests
python main.py
```

don't run debug logging on a shared host. tool arguments and reply text can end up in logs.

## credits

this bot is a remix, not an invention. these projects shaped it a lot, and all are worth a look:

- **[noodle](https://github.com/MatthiasLubbertsen/noodle)** by **Matthias Lubbertsen** — the biggest inspiration. the jev reply gate (`bot/ai/gate.py`, `bot/ai/jev.py`), semantic/embedding memory (`bot/ai/memory.py`, `bot/db.py`), long-reply paragraph chunking (`bot/utils/text.py`), the `flaron` directory lookup and exa web search/fetch fallback (`bot/ai/tools.py`), the `run_code` tool surface, quiet hours plus the proactive daily cap, the `# ` ignore prefix, and the "own slack account with a typing indicator" idea (`bot/user_gateway.py`) all started there. some of it was adapted, some reimplemented for a python/bolt-async stack.
- **[novabot-slack](https://github.com/aelithron/novabot-slack)** by **aelithron** — the daily recap flow (public recap → private recap, with a heads-up before it) in `bot/features/recaps.py`, the tier-2 private-channel request flow in `bot/features/access.py`, and the usergroup ping helpers (don't thread on a ping; post a safe 🧵 anchor) in `bot/features/threads.py` are adapted from it.

- **[nephthys](https://github.com/hackclub/nephthys)** (MIT) and **[nephthys-plus](https://github.com/hackclub/nephthys-plus)** (AGPL-3.0, with MIT for earlier contributions) — the help-channel first pass, FAQ canvas parsing, `?macro`-style snippets, the multi-approval anchor, and the quality/NPS habits. the ideas were reimplemented for this bot; no AGPL source was copied.
- **[gorkie](https://github.com/techwithanirudh/gorkie)** (AGPL-3.0) — lazy tool loading, delegated research/explore loops, approval cards, answer feedback, `/stop`, progress surfaces, on-demand skills, App Home, MCP and opt-in streaming. again, ideas and patterns only; no AGPL source was copied.
- **[dolly](https://github.com/hackclub/dolly)** — the public/private poll choice in `bot/features/polls.py`: public polls list each voter under their option like dolly's non-anonymous mode, private is the default. reimplemented; no source copied.
- **[Ping Police](https://github.com/ingoau/ping-police)** by **Ingo Wolf** — the warn-while-they're-still-typing idea behind `bot/features/ping_police.py`. a fresh implementation, not a copy of its code.

thanks to all of them for publishing their bots and writing them down. if something here should be credited more specifically, open an issue and it'll get fixed.

## license

mit. do whatever, just don't blame us.
