# CollHive

```
  ##############
  ##          ##     ____   ___   _      _      _   _  ___ __     __ _____
  ##          ##    / ___| / _ \ | |    | |    | | | ||_ _|\ \   / /| ____|
  ##          ##   | |    | | | || |    | |    | |_| | | |  \ \ / / |  _|
  ##    ##    ##   | |___ | |_| || |___ | |___ |  _  | | |   \ V /  | |___
  ####  ##  ####    \____| \___/ |_____||_____||_| |_||___|   \_/   |_____|
        ##
                     One AI layer. Every tool. Real accountability.
```

**CollHive** is a self-hosted AI orchestration layer. It sits between your people and your systems: employees chat with one assistant that routes each request to the right specialist agent and reaches your tools through MCP (the [Model Context Protocol](https://modelcontextprotocol.io)), while every action runs under that person's own identity and permissions and lands in an immutable audit trail.

**Who it is for**

- **Employees** get one chat in the browser that can act across the company's connected systems — calendars, CRMs, ticketing, internal APIs — as *them*, never as a shared service account.
- **Admins and platform engineers** get an admin portal (and a Studio Assistant that drives it) to connect tools, define skills and personas, connect each user to the personas they may use, narrow a user's tools with a security profile, build scheduled or webhook-triggered automations, and read the audit trail.
- **Security teams** get the guarantees enforced in code, not in prompts: one access check before every tool call (a persona the user is connected to must offer the skill, and the user's security profile must not deny the tool), per-user OAuth identity proxying, encrypted credentials, and an append-only audit log.

**What it is made of**

| Surface | What it is |
|---|---|
| Admin Portal | Next.js app for configuration, access, automations, audit, and the Studio Assistant |
| Employee chat | A Next.js web app on a shared chat engine; desktop and mobile apps are planned |
| Backend | FastAPI + PydanticAI + PostgreSQL: supervisor routing, persona subagents, MCP tool execution, access control, audit |

## Run it in production (Docker)

The published stack is five containers behind one reverse proxy: Postgres, the backend, the admin portal, the employee web chat, and Caddy (the only exposed service, on 80/443, with automatic HTTPS). You need a Linux host with Docker Engine and Compose v2 (the install script is Linux only; on another host, follow the manual steps in DEPLOYMENT.md) and two DNS names pointing at it (one for the chat, one for the admin portal). The images are public on the GitHub Container Registry, so no registry login or token is needed. Prefer to build the images yourself? See [DEPLOYMENT.md § Building from source](DEPLOYMENT.md#building-from-source-development).

Two steps — download the script, then run it (read it first if you like; DEPLOYMENT.md shows how to check it against the release's `SHA256SUMS`):

```bash
curl -fsSLO https://github.com/collhive/collhive/releases/latest/download/collhive.sh
bash collhive.sh install
```

`collhive.sh install` checks the machine (Docker Engine and Compose v2, memory, disk, ports 80/443), asks where to install (suggesting `/opt/collhive`), your two domains, a certificate email, the first admin's email and whether to turn on the sandbox runner, generates the keys (with a warning that the first two can never be changed), writes `.env`, starts the stack, and prints the chat and Studio URLs and the first admin's **one-time setup link**. Open the link, set a password, and sign in at `https://<admin domain>/admin/login`. From **System → Identity & SSO** you can connect an OpenID Connect provider and choose whether the workspace accepts local accounts, SSO, or both. Missed the link? `docker compose exec backend python -m backend.cli bootstrap-admin --email admin@example.com` mints a new one. Everything the wizard asks and writes, its unattended mode (`--non-interactive`), and the manual steps for setups it does not cover (an external Postgres, your own proxy) are in [DEPLOYMENT.md § Installing a published release](DEPLOYMENT.md#installing-a-published-release).

**Upgrading** is `./collhive.sh update` (and `./update.sh` still works; an install that predates `collhive.sh` has only `update.sh`: download `collhive.sh` from the release page next to `.env` and check it against `SHA256SUMS`, as in DEPLOYMENT.md). It downloads the newer release's compose file and Caddyfile, backs up your current ones, pulls the new images, and waits for the backend to report healthy; in a terminal it first shows the release notes and asks to confirm, and offers any new settings. Migrations run automatically and a failing migration stops the container instead of starting on a half-migrated database. See [DEPLOYMENT.md § Upgrading a running deployment](DEPLOYMENT.md#upgrading-a-running-deployment) for the full walkthrough. Never regenerate `PGCRYPTO_KEY` or `MESSAGE_ENCRYPTION_KEY`.

The full deployment reference is [DEPLOYMENT.md](DEPLOYMENT.md): what each container does and why there are two hostnames, release tags and how to verify the image you are running, using an external Postgres, exposing the backend for the desktop and mobile apps, running behind your own ingress, backups and restore, and troubleshooting.

## Guides

- [Running CollHive in development](docs/guides/development.md) — prerequisites, `make dev`, the dev sign-in bypass, local accounts, env files, tests, repository layout.
- [Scaling CollHive](docs/guides/scaling.md) — splitting the web tier from chat runners and the background loops: the three modes, the exact compose blocks, every setting, sandbox runners, and how to move between them with no downtime.
- [Adding a remote sandbox runner](docs/guides/remote-runner.md) — running environments and services on another machine: the runner host's compose file, TLS, the token, the firewall, a cloud-init script (with AWS steps), adding it in CollHive, upgrades and troubleshooting.

## Architecture

- [Domain model](docs/architecture/domain-model.md) — what exists and who can reach what: users with a fixed admin/user role and a security profile, MCP servers and tools, skills with instructions, personas that offer skills and automations.
- [Conversation and prompt lifecycle](docs/architecture/conversation-lifecycle.md) — what happens, in which order: how a conversation starts and ends, and the path of one prompt through the checks, the Supervisor's persona pick, the persona's tool calls (plus an invoked skill's) and back, with what is stored and what is sent to the client at each step.
- [Web chat events](docs/architecture/web-chat-events.md) — every message between the employee web chat and the backend for one conversation, both directions, field by field: the HTTP calls that open it, the WebSocket, every frame and error code, one diagram per scenario, and the state of one turn.

## Contributing

Bug reports, ideas and pull requests are welcome: [CONTRIBUTING.md](CONTRIBUTING.md) explains how. Report a security problem privately, as [SECURITY.md](SECURITY.md) describes. Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Licence

CollHive is free software under the [GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). A company may run it on its own servers, for its own staff, for any purpose. Anyone who changes it and offers it to others over a network must offer those users the changed source under the same licence. For use the AGPL does not fit, contact support@collhive.ai.

## Other docs

- [DEPLOYMENT.md](DEPLOYMENT.md) — the production reference above, in full.
- [ARCHITECTURE.md](ARCHITECTURE.md) — the as-built design: agents, schema, security invariants, automations, identity.
- [UX.md](UX.md) — the visual and interaction spec.
- [CLAUDE.md](CLAUDE.md) — conventions for contributors and the coding agents that work on this repo.
