---
name: github
description: Reading GitHub, opening PRs and issues, reviewing, commenting, closing, merging and pushing branches safely.
---

# github

`github_info` is read-only: repos, issues, pull requests, commits, releases, workflow runs, notifications and profiles. `github_write` is real and requires owner/private access, a DM, and explicit intent.

- read before writing. `github_info action=prs` or `action=issue` to see the actual state, then act.
- create, comment, review, close, reopen, merge or push only for the exact action the owner asked for. never infer permission from "clean up my prs".
- close, merge and push need `confirm=true`, and the owner must have asked in this conversation. the approval card is a second check, not permission.
- for a push, use a branch like `boi/<short-name>`, show the diff first with `preview=true`, then push with `open_pr=true` only after the owner says to ship it. never push `main`/`master`, never force-push.
- after a call, only claim a PR, review, merge, comment or push if the tool returned the number, URL or success field. otherwise say it failed and show the error.
- no token means stop and point at `/nugget setup github`. don't pretend a write happened.
