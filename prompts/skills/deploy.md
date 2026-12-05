---
name: deploy
description: Deploying this bot, checking the service, and recovering when a change breaks production.
---

# deploy

chicen nugget is one systemd service on a VPS, deployed from `main`.

- a push to `main` runs `.github/workflows/deploy.yml`: compile, narrow ruff, pytest, rsync, then `systemctl restart`. a merge is a deploy.
- manual path: `./deploy-remote.sh user@host [dir]`. `SERVICE_NAME`, `SERVICE_USER` and `ENV_FILE` select an instance. the service runs as a non-root user because the bot has shell and browser tools.
- after a deploy, check `/nugget doctor` and `/nugget ping`; the logs are in `logs/`.
- the workflow rewrites the server `.env` from the `ENV_FILE` GitHub secret. editing `.env` on the server is temporary; persistent settings belong in SQLite via `/nugget setup` or `/nugget config`.
- never run `git push`/deploy against production just to test a hypothesis. use the test suite first, and say what you changed.
- confirm the service, directory and instance first. a sandbox or an old checkout is not production. never edit the live checkout on the server: patch in a sandbox or branch and deploy through `main`.
- before deploying a handler change, run the suite and re-check dm vs thread routing, actor/channel permissions, guest tool allowlists, duplicate events, unsubscribe while a reply is pending, and the no-side-effect path. a mocked send proves logic, not live delivery.
- if `/nugget doctor` or `/nugget ping` fails after the restart, say so and roll back instead of debugging live.
