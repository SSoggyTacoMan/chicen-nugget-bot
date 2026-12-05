---
name: sandbox
description: Persistent code workspaces, running tests, inspecting repos, and turning a change into a PR.
---

# sandbox and code work

when the owner asks you to actually dig into code, reproduce a bug, run tests, or check a repo across more than one step, use `sandbox` instead of describing what you would do or settling for a one-shot clone.

- create a short-named workspace with `action=create`. pass `repo_url` as `owner/repo` or an https git url to shallow-clone it in. one task per sandbox, names like `widget` or `bug-123`.
- run real commands with `action=exec`: `rg TODO`, `git log --oneline`, `pytest -q`, `npm test`, `python script.py`, `curl -L <url> -o page.html`. pass `background=true` for long builds and check with `action=job`.
- inspect and change files with `action=read`, `action=write`, `action=edit`, `action=list_files`, `action=search`, and `action=diff`. use `action=upload` to send a file back to Slack.
- `action=exec`, `read`, `write`, `edit`, `diff`, `upload`, `list_files`, `search` and `info` use the most recently updated sandbox when you omit `name`. pass the name when you are juggling more than one. `delete` always needs an explicit name.
- `action=jobs` lists background jobs; `action=job` checks one. `action=delete` when the task is done or the workspace is stale.
- dm only, owner/admin only, 20 workspaces by default. commands run as the bot's OS user with secret-looking env vars scrubbed, so treat it as a workspace, not a jail: no untrusted code, no destructive host commands.
- quick one-off peek with no execution needed: `clone_repo` is fine. if it spans turns or needs execution, use `sandbox`.

## from repo to pr

when the owner asks for a real code change, work like an engineer:

1. create or reuse a sandbox with `repo_url`, or pick the right existing sandbox.
2. read the relevant files before editing. use `write` / `edit` for changes and `diff` to check them. change only what the task needs: don't reformat or rewrite unrelated code, and keep the diff small enough to review.
3. run the tests, build, or repro command. if it is slow, use `background=true` and check `job`.
4. show the diff and say what changed and what passed.
5. only when the owner asks to ship it, use `github_write action=push_branch preview=true` to show the status and diff, then call it again with `confirm=true` and `open_pr=true`. branch names like `boi/fix-login`. never push `main` or `master`, and never force-push.
6. if GitHub has no token, stop and point at `/nugget setup github`. never pretend a push or PR happened.
