# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Status

CollHive is a **mature, actively-developed** enterprise AI orchestration layer (single-tenant FastAPI + PydanticAI + SQLAlchemy backend; Next.js admin portal; Next.js employee web chat). The original 10-phase build (Phases 0–8) has shipped — see [`ARCHITECTURE.md`](ARCHITECTURE.md) §Roadmap for the as-built arc and the open forward-looking epics.

### Where knowledge lives — the repo docs are the source of truth, NOT agent memory

**Do NOT write durable facts, conventions, or preferences to Claude's personal/project memory store.** Anything that should persist goes in the version-controlled docs, so it's visible to the whole team and can't drift:

- Project conventions and standing rules for agents, each with the lesson behind it → `CLAUDE.md` (this file), `docs/claude-roles/CLAUDE-THINKER.md`, `docs/claude-roles/CLAUDE-CODER.md`, `docs/claude-roles/CLAUDE-REVIEWER.md`, `docs/claude-roles/CLAUDE-DESIGNER.md` — one short bullet per rule, with the why; not a diary
- Design, as-built behaviour, schema, invariants, roadmap → `ARCHITECTURE.md`
- Visual + interaction spec → `UX.md`
- Open work, tickets, epics, decisions, follow-ups → **GitHub Issues** (this repository's)
- What a change did and why, what was tried, verbatim test output → the pull request body and its review comments
- The diff itself → git history
- **No issue or PR numbers in the codebase.** Code, comments, docs and messages never cite a ticket (`#123`, "issue 123", "PR 45 review", a review finding's code like `MINOR-2`, an epic's slice code). File and directory names count too: an e2e spec is named for what it checks, never `123-some-check.spec.ts`. The tracker is not part of the repo: a number means nothing to a reader without access to it, and it outlives the tracker it points at. Write the reason itself next to the code ("an empty value crashed the boot"), and keep a date where the decision matters ("decision 2026-12-09"); the ticket belongs in the PR body and the commit message. `backend/tests/unit/test_no_ticket_refs.py` scans every tracked file and fails on a `#123`, a review code, a ticket-numbered file or directory name or a ticket-numbered link anchor; its allowlist holds the few lines whose `#NNN` is data.
- No diary or verification-log narrative in shipped files (`.env.example`, compose files, source) — an "I checked X on this date and it passed/failed" account of what an agent did belongs in the PR that did the verifying, not in the file itself. This does NOT forbid the `decision <date>` provenance convention used throughout this codebase (why a choice was made, and when it was decided) — it stays, since it informs a reader going forward rather than narrating an agent's past session. A public template (`.env.example`) shipped an agent's own "✅ VERIFIED 2026-08-21 …" diary, dated checklist and all, and stayed there until it was noticed — every reader of that file downstream inherited an agent's private working notes as if they were part of the product.

Personal memory was retired **2026-08-06** (its contents were folded into these docs). If you learn something worth remembering, put it in the relevant doc above — never in memory.

## Where the history lives (no maintenance log)

There is deliberately **no maintenance log in this file** any more (retired 2026-09-04, the maintainer's call). It had become a per-PR narrative that every PR appended at the same line, so any two PRs touching it conflicted, and it loaded ~310 KB into every agent session (`CLAUDE.md` was 328 KB; it is 22 KB now). Every fact it held has a home in the list above. A PR that touches behaviour updates the doc that owns it in the same commit (`.github/pull_request_template.md` asks which). **Do not add a log entry anywhere.**

## Native apps (parked)

The desktop (Electron) and mobile (Expo) apps are **not in this repository** until they are delivered (decision 2026-12-10): neither had shipped, and keeping them meant every change to the shared chat packages had to keep two unused apps compiling. The backend keeps the API they use — the `X-CollHive-App-Version` / `426` check, the local-tool relay to the desktop (a `local` MCP server's call pauses with "Needs your desktop" when no desktop is connected), the `collhive://` sign-in return (and `exp://` while `DEV_AUTH_BYPASS` is on), and `dev_auth_enabled` — so they plug back in without backend work. Don't remove that API as dead code, and don't build new features only for the native apps until they return. **Local MCP servers are parked with them** (`LOCAL_MCP_SERVERS_PARKED` in `backend/constants.py`): a local server runs only through the desktop app, so Studio hides the "Local" kind on "Add a server" (and the list's Local filter while none exists), and the Studio Assistant is not offered `create_local_mcp_server` (`PARKED_ADMIN_TOOLS`; still registered and tested). Studio reads the switch from `GET /api/admin/system/features`. Existing local servers stay editable and the API is unchanged; set the constant to `False` when the desktop app returns. ARCHITECTURE.md, UX.md and the chat-events doc still describe their behaviour, since the protocol is live.

## Local Dev Auth Bypass

To develop locally without a real OIDC provider, set one env var (`DEV_AUTH_BYPASS` in `backend/.env.dev`) — it drives the "Sign in as dev admin" button on every surface:

```bash
# backend/.env.dev  (auto-loaded by the server — no manual export needed)
DEV_AUTH_BYPASS=true
# DEV_AUTH_EMAIL=dev@collhive.local  (optional, sets the dev admin email)
# DEV_AUTH_TOKEN=dev               (optional, the Bearer token string the client sends)

# (No client env needed.), the "Sign in as dev admin" button on
# every surface is driven solely by the backend's DEV_AUTH_BYPASS,
# surfaced via `dev_auth_enabled` in GET /api/tenant/config.
# NEXT_PUBLIC_DEV_AUTH was retired — do not reintroduce it.
```

`backend/.env.dev` is auto-loaded at startup via `python-dotenv`; a shell export still wins (`override=False`). Copy `backend/.env.dev.example` to `backend/.env.dev` and uncomment the lines you need. The file is gitignored. (Root `.env` is the separate, compose/production file; see the `docs/guides/development.md` §Which env file feeds which runtime.)

Then visit `/admin/login` and click "Sign in as dev admin". The backend will seed a dev admin user (`role='admin'`, identified by `sso_subject='dev:bypass'` — there is no seed role) on first use. A yellow banner in the admin layout confirms bypass mode is active. Once you turn `DEV_AUTH_BYPASS` back off, that seeded user is hidden from the users list, refused as a reactivation target, deactivated at boot, and never counted as an admin able to sign in — turning the bypass back on reactivates it and everything just works again, no manual cleanup needed.

The bypass grants **no DEBUG** by itself. The DEBUG switch (chat header, Studio Assistant) and its raw model request/response payloads are gated only by the per-user grant `users.debug_enabled`, which an admin sets per user (`PATCH /api/admin/users/{id}/debug`), or a group's (direct OR any group; Show usage takes the most permissive per box). The seeded dev admin is created with that grant on, and gets it back on its next request through the bypass (every dev-token request and WebSocket turn) if it was turned off, so local dev keeps DEBUG out of the box. Any other account, admins included, needs the grant.

For the web app, set `DEV_AUTH_BYPASS=true` in `backend/.env.dev` — that's all. Then visit `http://localhost:3001/login` — the login page shows a gold "Sign in as dev admin" button that calls `GET /api/auth/web/dev-login` and creates a session. No IdP needed for local web development. (The old auto-login via `GET /api/auth/web/login` no longer mints sessions; that endpoint is OIDC-only.)

**`NEXT_PUBLIC_DEV_AUTH` is fully retired (removed 2026-06-23; web/electron/mobile, admin) — do not reintroduce it.** The "Sign in as dev admin" button's visibility on every surface is driven entirely by the backend: `GET /api/tenant/config` returns `dev_auth_enabled` (computed from the backend's `DEV_AUTH_BYPASS`), which each shell reads (admin via `useDevAuthEnabled()`, web via `loadBranding().devAuthEnabled`; the parked native apps read the same field).

The backend refuses to start if `DEV_AUTH_BYPASS=true` and `ENVIRONMENT=production` or `ENVIRONMENT=prod` are set.

The bypass also gates the mobile `exp://` (Expo Go) return-URL scheme: it is accepted only while `DEV_AUTH_BYPASS=true`; every other deployment, staging included, accepts `collhive://` only (an `exp://` URL can point at any host's Expo project). See `backend/auth/native_return.py`.

If you see a `Received dev token but DEV_AUTH_BYPASS=true is not set in this backend's environment` warning in the backend logs, a client sent the dev token but the backend doesn't have bypass enabled — set `DEV_AUTH_BYPASS=true` in `backend/.env.dev` and restart the backend.

Optional env vars (set in `backend/.env.dev`):

| Var | Default | Purpose |
|---|---|---|
| `PUBLIC_URL` | (required on first boot) | Externally-visible URL of this CollHive deployment. Seeds `tenant_config.public_url` on first run; vestigial thereafter. Must be `https://` in production. |
| `LOG_DIR` | `backend/logs` | File log directory |
| `LOG_LEVEL` | `INFO` | Log level (DEBUG/INFO/WARNING/ERROR/CRITICAL). Set `DEBUG` in your local `backend/.env.dev` for verbose dev logging. |
| `LOG_REQUEST_BODIES` | `false` | If `true`, log request body on 4xx/5xx responses (truncated to 1 KB). Opt-in; never leave on in production. |
| `CORS_ALLOW_ORIGINS` | `https://localhost:3000,http://localhost:3001,http://localhost:5173,file://` | Comma-separated CORS allowlist |
| `DATABASE_URL` | unix-socket `postgresql+asyncpg:///collhive` | DB connection URL |
| `DB_STARTUP_TIMEOUT_SECONDS` | `5.0` | Per-attempt `SELECT 1` timeout for the startup DB probe (`backend/db/startup_probe.py`) that runs at the very top of `lifespan`, before `seed_all()` or any background task. |
| `DB_STARTUP_RETRIES` | `5` | Total connection attempts (capped exponential backoff between them) the startup DB probe makes before logging one `CRITICAL` line and hard-exiting — so a container that starts a beat before its own Postgres still comes up cleanly instead of failing on attempt 1. |
| `WEB_SESSION_SIGNING_KEY` | insecure dev default | HMAC-SHA256 key for the `collhive_web_session` cookie (see `backend/auth/session.py`). Set 32+ random bytes in production (`openssl rand -hex 32`). Rotating invalidates all active sessions. Backend refuses to start with the dev default if `ENVIRONMENT=production`. |
| `WEB_ALLOWED_ORIGIN` | `` (unset) | Employee web app (`apps/web`) frontend origin for the **CORS allowlist only** (startup security boundary). On first boot (or one-time backfill when `tenant_config.frontend_url IS NULL`), seeded into `tenant_config.frontend_url` so existing deployments carry over the value automatically. After that, redirect targets (post-login/post-logout) are driven by `tenant_config.frontend_url` (admin-editable via Branding page), falling back to `public_url` for same-origin deployments. |
| `MESSAGE_ENCRYPTION_KEY` | (dev default; refused in production) | Master key for per-user conversation-message encryption. HKDF-SHA256-derived per user; rotating invalidates all stored messages. Generate with `openssl rand -hex 32`. |
| `BLOB_STORE` | `filesystem` | Which `BlobStore` backend (`backend/storage/`) NEW attachment writes use. `filesystem` (`FilesystemBlobStore`, under `BLOB_DIR` below) is the default and the only backend with a real implementation out of the box; `s3` is a recognized-but-unimplemented value (a future backend). **`postgres` is no longer a valid value here** — it refuses to boot, naming the change, since the decision to drop the transition means no migration path off it; existing `postgres`-backed rows stay readable forever regardless (dual-read — see below). Resolved once at startup, like `PROCESS_ROLE` — an unrecognized or refused value refuses to boot with one CRITICAL line. Reads/deletes of an *existing* attachment ignore this var entirely and instead follow that row's own `message_attachments.storage_backend` (dual-read) — see ARCHITECTURE.md's "Attachment storage" section. |
| `BUS_BACKEND` | `postgres` | Which `Bus` backend (`backend/bus/`) this process uses to reach the others in real time (live chat frames, Stop and the local relay across processes, the sidebar dots). A closed set with one value, `postgres` (LISTEN/NOTIFY); validated at startup like `BLOB_STORE` — an unrecognised value, an explicit empty one included, refuses to boot with one CRITICAL line (`main._check_bus_backend`). Started for `PROCESS_ROLE` `all` and `web`; a `worker` runs no chat and starts none. |
| `BUS_DATABASE_URL` | (unset → `DATABASE_URL`) | The **direct** Postgres URL the bus's ONE dedicated LISTEN connection per process uses (outside the SQLAlchemy pool, but counted in Postgres's `max_connections`). Set it only when `DATABASE_URL` goes through PgBouncer in transaction mode, which does not support LISTEN — see DEPLOYMENT.md "The live bus". Passed through by `docker-compose.prod.yml` (empty means unset). |
| `BLOB_DIR` | `/data/blobs` | The FIXED container-side path `FilesystemBlobStore` writes ciphertext under — not itself an operator knob in a Docker deployment: `docker-compose.prod.yml` bind-mounts `BLOB_DATA_PATH` (below) onto this exact path, and only that host-side var is meant to change. Checked for existence + writability at startup (creating it if missing) — refuses to boot with a `chown` hint otherwise, never degrading; `backend/docker-entrypoint.sh` performs the identical check at the shell level first. Set this directly only for a bare-metal/non-Docker install. |
| `BLOB_DATA_PATH` | `./data/blobs` | **Compose-only — not a backend/Python env var; `backend/constants.py` has no `ENV_`/`DEFAULT_` pair for it.** The HOST-side directory `docker-compose.prod.yml` bind-mounts onto the container's `BLOB_DIR` (`/data/blobs`) — set this in `.env` (read by Compose itself) only if you want attachment files on a different disk/mount than the default, next to the compose file. Not part of the `pg_dump` backup step — see DEPLOYMENT.md's "Backups" section for backing it up alongside the dump. **Must be owned by uid:gid `10001:10001`** — the backend container's fixed, pinned non-root user (`backend/Dockerfile`) — before the FIRST `docker compose up -d` (Compose otherwise creates a missing bind-mount source root-owned, and the entrypoint's own writability check then crash-loops). `collhive.sh update` fixes this automatically on every upgrade (plain `chown`, then `sudo -n chown` if that fails) and — refuses to proceed to `up -d` at all if BOTH fail, printing the exact `sudo chown -R 10001:10001 <path>` command; it deliberately never falls back to a world-writable `chmod 1777` (a world-*listable* root would let any local user enumerate every attachment owner's user id). `collhive.sh install` does the same on a fresh install; a by-hand install needs this one step — see DEPLOYMENT.md's "Installing a published release" section. |
| `OIDC_ISSUER` | (unset) | **Seed-only.** Populates `tenant_config.oidc_issuer` on first boot (or one-time backfill if `oidc_issuer IS NULL`). Ignored at runtime — DB is authoritative. |
| `OIDC_CLIENT_ID` | (unset) | **Seed-only.** Populates `tenant_config.oidc_client_id` on first boot. Ignored at runtime. |
| `OIDC_AUDIENCE` | (unset) | **Seed-only.** Populates `tenant_config.oidc_audience` on first boot. Ignored at runtime. |
| `OIDC_JWKS_URI` | (deprecated) | **Ignored.** JWKS URI is now derived via OIDC discovery (`{issuer}/.well-known/openid-configuration`). This var is no longer read at any point. |
| `BOOTSTRAP_ADMIN_EMAIL` | (unset) | **First-boot seed only**. If set and no active local admin exists yet, the backend creates THE bootstrap admin (`auth_source=local`, `role='admin'`, active, `is_bootstrap_admin=true` — schema-enforced, at most one row can ever carry this flag) and logs a one-time setup link at INFO. Unset means "don't bootstrap" — a restart with the var still set is a no-op once the bootstrap admin exists (independent of whether they've set a password yet). Re-mint a fresh link any time with `python -m backend.cli bootstrap-admin --email <email>` (idempotent — a different email than the existing bootstrap admin's re-issues that account's link rather than minting a second). |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted reverse-proxy allowlist passed to uvicorn as `--proxy-headers --forwarded-allow-ips=...` (`backend/docker-entrypoint.sh`) — without it, `X-Forwarded-For` from a fronting proxy (e.g. the shipped Caddy) is discarded and `request.client.host` (what the local-login rate limiter keys its per-IP bucket on) is always the proxy's own address. Set to the proxy's address, or `*` for a single trusted proxy with no published backend port (see `docker-compose.prod.yml`) — see `DEPLOYMENT.md`. |
| `PROCESS_ROLE` | `all` | `all` (HTTP + every background loop + an in-process chat runner — this default is the only mode `make dev` and a single-container install need); `web` (HTTP only, zero loops, runs no chat turns - it only enqueues prompts and relays frames — scale to N replicas); `worker` (loops only, no HTTP — run via `python -m backend.worker`, never `uvicorn backend.main:app`). Invalid value refuses to start with one clear line. See ARCHITECTURE.md §Process Roles and `DEPLOYMENT.md`'s "Process roles" section. |
| `WORKER_ROLES` | `housekeeping,scheduler` | Read ONLY when `PROCESS_ROLE=worker`. Comma list of `housekeeping` (manifest refresher + 5 reapers + the sandbox-runner health check, `backend/housekeeping.py`; leader-locked via a fixed PG advisory key so exactly one instance runs it) / `scheduler` (the automation scheduler — already multi-instance-safe, scales out freely) / `orchestrator` (execution-environment build and test jobs; not in the default; `all` always runs it) / `chat` (a chat runner that claims and runs queued chat turns, with its own LISTEN connection; not in the default; `all` always runs one in-process, `web` never does). `PROCESS_ROLE=worker` with this resolving to no roles refuses to start. |
| `RUN_CONCURRENCY_LIMIT` | `8` | An env var as of decision 2026-09-08. How many manual/webhook "Run now" automation runs ANY ONE PROCESS may have in flight at once — checked (and reserved) atomically in `backend.automations.manual_run.start_manual_run` before any DB work; beyond it, `TooManyRunsInFlightError` -> 429. Also feeds `all`/`web`'s computed `DB_POOL_SIZE` below. Resolved and validated once, at import, in `backend/constants.py` — must be >= 1; a non-integer or < 1 value raises with this variable's own name in the message, not a bare traceback. |
| `CHAT_RUNNER_CONCURRENCY` | `32` | How many chat turns ONE process runs at once (`backend/turns/` — the in-process turn runner's slot cap, `backend/constants.py`). A turn over it waits in the database queue, its prompt's `turn_status` `queued` ("Waiting to start…"), and is claimed oldest first as a slot frees on any runner. A turn holds no DB connection while it waits on a model, a tool or a sandbox, so this is NOT the pool size. Resolved and validated once, at import, like `RUN_CONCURRENCY_LIMIT` — must be an integer >= 1; anything else raises naming this variable. The per-user cap of running turns (default 5) is not an env var: it is admin-set, `system_config.chat_user_running_turns_limit` (Admin → System → Chat & Data). Every chat runner (the `all` process's in-process one and each `chat` worker) has this many slots; a chat worker's DB pool is computed from it (`_resolve_pool_size`, one connection per 2 slots (`CHAT_RUNNER_SLOTS_PER_CONNECTION`) + headroom). |
| `CHAT_RUNNER_POLL_SECONDS` | `3` | How often a chat runner looks at the runner queue without a wake-up (NOTIFY gives the fast pickup, the poll guarantees one). Resolved and validated once, at import (`backend/constants.py`) - must be a number > 0, else it raises naming this variable. Passed through by compose to `backend` and `chat-runner`. |
| `CHAT_QUEUE_STALL_SECONDS` | `60` | `/api/health`'s `chat_runner` check is down when the oldest queued chat turn has waited longer than this (also down when no runner is alive). Validated at import like the poll. |
| `DB_POOL_SIZE` | computed from `PROCESS_ROLE`/`WORKER_ROLES` | SQLAlchemy engine `pool_size`, computed at engine creation (`backend/db/session.py::_resolve_pool_size`) — `all`/`web`: `RUN_CONCURRENCY_LIMIT + POOL_HEADROOM` (10); `worker`: `POOL_HEADROOM` + 1 for `housekeeping` + 1 for `scheduler` + 3 for `orchestrator` + one per 2 slots of `CHAT_RUNNER_CONCURRENCY` for `chat` (4 with the default `housekeeping,scheduler`; 18 for a default `chat` worker). An explicit value here always overrides the computed default. A non-integer value raises with this variable's own name in the message, not a bare traceback. |
| `DB_MAX_OVERFLOW` | `10` | SQLAlchemy engine `max_overflow` — same "explicit always wins, named error on a bad value" posture as `DB_POOL_SIZE` above. Not role-computed (10 for every role). |
| `WORKER_SCHEMA_WAIT_RETRIES` | `60` | `backend/worker.py`'s "wait for the schema to reach migration head" retry count (deliberately separate from `DB_STARTUP_RETRIES` below, which caps a *reachability* `SELECT 1`, not this "the backend entrypoint may still be migrating" wait). 60 × the poll interval below = up to 5 minutes by default. |
| `WORKER_SCHEMA_WAIT_POLL_SECONDS` | `5.0` | Poll interval for the wait above. |
| `ENVIRONMENTS_ENABLED` | `false` | In `all` mode (`make dev`), serve the sandbox-runner in-process on 127.0.0.1 if Docker answers a ping; refused outside the dev environments (`ENVIRONMENT` unset/`development`/`dev`/`test`). |
| `SANDBOX_RUNNER_URL` | (unset) | Where the backend and worker reach the sandbox-runner. Unset = environments report "not configured". `http://` only for the internal hosts (`sandbox-runner`, `localhost`, `127.0.0.1`, `::1`); anything else needs `https://` or boot is refused. **Seed-only on the backend and workers:** it seeds the Default row of `sandbox_runners` when that table is empty; after that the runners are managed under Admin → System → Sandbox runners. |
| `SANDBOX_RUNNER_TOKEN` | dev default | Bearer token on every runner route, the same value on the runner and its callers. The dev default is refused outside the dev environments. On the backend and workers it is seed-only (the Default runner's token); the runner process still reads it as its own token. |
| `SANDBOX_RUNNER_BIND` | `0.0.0.0:8100` | The runner's listen address (`PROCESS_ROLE=sandbox-runner`). Ignored by the dev in-process runner, which is always loopback. |
| `SANDBOX_RUNNER_TLS_CERT` / `_KEY` / `_CA` | (unset) | TLS for a remote runner: the cert/key on the runner (both or neither), and an optional private CA on callers. Callers always verify. |
| `ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS` | `120` | How long a chat or automation call waits for an environment session's sandbox to start (1–3600). A `starting` row older than this plus 30 s counts as dead. |
| `ENVIRONMENT_RUNTIME` | `runc` | Container runtime for sandboxes, `runc` \| `runsc` (closed set). `runsc` (gVisor) is unverified. |
| `ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES` | `1048576` | A sandbox command's output cap, enforced while it streams (128 KiB–64 MiB). |
| `DOCKER_HOST` | (unset) | Read **only** by the sandbox-runner (aiodocker's discovery when unset). Enforced by the static test. |
| `SANDBOX_RUNNER_GPUS` | `none` | Read only by the sandbox-runner: which GPUs it may hand to sandboxes. `none`, `all`, or a comma list of `nvidia:<index or UUID>` / `amd:renderD<N>` / `intel:renderD<N>` (Intel only when listed, never by `all`). Each is checked at boot with a probe container (`nvidia-smi`; for AMD, `/dev/kfd` and the render node; for Intel, the render node only), else boot is refused (also with `ENVIRONMENT_RUNTIME=runsc`, or one device listed twice). An NVIDIA GPU's id is its UUID whatever form was listed. Passed through by `docker-compose.prod.yml`. CollHive gives GPU sandboxes only to a runner marked dedicated in the admin page. |
| `SANDBOX_RUNNER_ID` | `default` | Read only by the sandbox-runner. A slug (`[a-z0-9][a-z0-9-]{0,62}`, else boot is refused); every sandbox and sandbox network it creates is labelled `collhive.runner_id`, and it acts only on its own (unlabelled ones belong to `default`). Set a distinct id only when two runners share one Docker daemon; never change it on a live install (see DEPLOYMENT.md). |
| `SANDBOX_NETWORK_SUBNET` | `172.31.255.192/26` | **Compose-only.** The subnet of the internal `sandbox` network (created on every install, empty unless the `environments` profile runs). Change it only if the range collides with a network the host must reach. |
| `EGRESS_PROXY_BIND` | `0.0.0.0:3128` | The egress proxy's listen address (`PROCESS_ROLE=egress-proxy`); the runner reads its port for the sandboxes' `HTTP_PROXY`. Same value on both. |
| `EGRESS_PROXY_CONTAINER` | (unset) | Read by the sandbox-runner: the proxy's container name (compose: `collhive-egress-proxy`). Unset = no proxy, so internet-enabled sandboxes are refused. The container must also be running and labelled `collhive.egress_proxy=true`. |
| `ENVIRONMENT_SANDBOX_NETWORK_POOL` | `10.213.0.0/16` | Read by the sandbox-runner: the private IPv4 range carved into one /29 per internet-enabled sandbox. Anything not private IPv4 with zero host bits and room for one /29 refuses boot. |
| `EGRESS_NETWORK_SUBNET` | `172.31.255.128/26` | **Compose-only.** Subnet of the `egress` network the proxy uses to reach the internet. |
| `DOCKER_GID` | `999` | **Compose-only.** The host's `docker` group id, passed to the `sandbox-runner` service's `group_add` so its non-root user can open the socket. |
| `USER_TOOL_VIEW_TTL_SECONDS` | `86400` | How long an employee's tool view of a per-user static MCP server (`user_mcp_tool_views` — the tool names a `tools/list` made with their own credential returned) is trusted before a dispatch re-fetches it (`backend/services/user_tool_views.py`). Resolved and validated once, at import, in `backend/constants.py` — must be an integer from 1 to 31536000 (one year); anything else raises at import naming this variable, never mid-turn. |
| `RELEASE_VERSION` | (unset) | **Set at image build time** (a `backend/Dockerfile` build argument, passed by `release-qa.yml`), never by an operator: the release this image is, `X.Y.Z`. Unset = an unreleased build. Shown on the admin Overview (`GET /api/admin/system/version`). A value that does not parse is treated as unset with a WARNING, never a boot refusal. |
| `RELEASE_COMMIT` | (unset) | Build-time, like `RELEASE_VERSION`: the git sha the image was built from (7–40 hex). `make dev` exports it from `git rev-parse HEAD`; the backend never runs git. |
| `RELEASE_BUILT_AT` | (unset) | Build-time, like `RELEASE_VERSION`: when the image was built, ISO-8601 UTC. |

### Local accounts

Local, password-based login coexists with SSO — see [ARCHITECTURE.md §Identity — Local Accounts](ARCHITECTURE.md#identity--local-accounts) for the full design (session mechanism reuse, credential-version staleness, bootstrap-admin recovery path, and the explicit "not user management" boundary). First-run summary: set `BOOTSTRAP_ADMIN_EMAIL` in `backend/.env.dev` before the first boot (or run `python -m backend.cli bootstrap-admin --email <email>` afterwards), start the backend, and use the one-time setup link it logs at INFO — `{public_url}/setup/{token}` (the employee web app's setup page; the same token also works at `/admin/setup/{token}` on the admin portal origin) — to set the admin's password, then sign in at the admin portal. `tenant_config.auth_sources` (`local | oidc | both`) defaults to `local` on a fresh install with no `OIDC_ISSUER` configured, or `oidc` when one is (mirrors migration 0097's own backfill rule for an upgraded deployment) — it controls which login method(s) the login pages show, and is admin-editable from **System → Identity & SSO → Authentication** (`PATCH /api/admin/tenant/auth-sources`, or the `set_auth_sources` Admin Control tool — both share one guard-railed service function, `backend.services.tenant_config.set_auth_sources`: refuse `oidc` unless BOTH a full OIDC config (issuer + client ID) AND an active bootstrap admin with a password exist, refuse `local` unless an active local admin has actually set a password, always allow `both`; enforced server-side on the OIDC entry points too, not just presentational — see ARCHITECTURE.md). Both setup-token API calls (`POST /api/auth/local/setup`) and the login call take their payload in the request body only — never in the URL, so nothing credential-like reaches the access/exception logs. Related constants (`backend/constants.py`): `MIN_LOCAL_PASSWORD_LENGTH` (12), `SETUP_TOKEN_TTL_HOURS`/`SETUP_TOKEN_BYTES`, `LOGIN_RATE_LIMIT_PER_EMAIL_*`/`LOGIN_RATE_LIMIT_PER_IP_*`, `FORWARDED_ALLOW_IPS`.

Logs are written as JSON (one object per line). Every record has `ts` (ISO-8601 ms), `level`, `logger`, and `msg`. During an HTTP request, every record also carries `request_id` — read from the inbound `X-Request-Id` header or generated as a UUID if absent. The same ID is reflected on the response's `X-Request-Id` header so clients can correlate. To trace one request end-to-end: `grep '"request_id":"<id>"' backend/logs/app.log | jq .`

## Commands

Once Phase 0 is complete, the Turborepo pipeline and Makefile define all common tasks:

```bash
make dev           # Start FastAPI dev server + Next.js dev server
make build         # Full build: codegen → build
make test          # Run all tests
make update        # git pull + install + migrate + codegen + build

turbo run codegen  # Extract openapi.json and generate TypeScript types

make e2e-up        # One-command local Playwright environment: createdb + migrate the
                   #   e2e database, start the backend, build+start the admin portal and
                   #   employee web app in production mode, wait for all three to be ready. Safe
                   #   to re-run — already-running services are left alone. Override via
                   #   env vars (E2E_DB, E2E_BACKEND_PORT, …) — see scripts/e2e-env.sh.
make e2e-down      # Stop what e2e-up started. Leaves the database in place.
make e2e           # e2e-up, both Playwright suites (test:e2e + test:e2e:web), e2e-down —
                   #   even on failure. See docs/claude-roles/CLAUDE-CODER.md's "e2e (admin portal)" /
                   #   "e2e (web)" sections for what each step does and why.

python scripts/docker-context.py  # Simulate the Docker build context without
                   #   Docker installed: re-implements .dockerignore's matching rules to print
                   #   the context's file count/size and verify every Dockerfile's COPY sources,
                   #   and everything the two Next builder stages trace, survive it. See
                   #   DEPLOYMENT.md's "Building from source" section.
```

**Backend tests (pytest + Testcontainers):**

```bash
pytest -n auto --dist loadfile backend/tests/   # All backend tests, in parallel (what `make test` and CI run).
                                             #   Export TEST_DATABASE_URL and TEST_DATABASE_URL_ASYNC first, pointing
                                             #   at one of collhive_test_a..g — the shared default `collhive_test` no longer exists
                                             #   locally, by design, so an unconfigured run fails fast instead of colliding. CI
                                             #   provides its own container DB. Each worker copies that database to `<base>_gwN`
                                             #   (dropped at the end, leftovers of a killed run on the next one), so the role needs
                                             #   CREATEDB — a run that lacks it, or finds another session connected to that database, stops at once naming the fix. PYTEST_WORKERS sets the
                                             #   count (default min(4, cores); 0 = serial). Tests marked `serial` run alone after
                                             #   the parallel pass (skipped when none is marked). 4 workers: about 17–20 min on a 4-core machine (serial: ~65).
pytest backend/tests/                        # The same suite serially (no -n): one database, serial tests in place.
pytest backend/tests/contracts/              # Schema contract tests
pytest backend/tests/integration/            # Integration tests (require Postgres)
```

**Database migrations (Alembic):**

```bash
alembic upgrade head                         # Apply all pending migrations
alembic revision --autogenerate -m "desc"    # Create new migration
alembic downgrade -1                         # Rollback one step
```

**Commit hook vs CI (lint and format):**

```bash
npm run format     # every formatter, whole repo: ruff format + import order, biome format + import order, trailing whitespace, end of file
npm run fix        # format, then the safe auto-fixes (ruff check --fix, biome check --write); run before lint
npm run lint       # every CI check, whole repo (CI's required Lint job runs exactly this)
```

The git commit hook (`.pre-commit-config.yaml`) only formats and never fails a commit on a rule. CI's Lint job runs every check, formatting included: `ruff check` (all rules) and `ruff format --check`, `biome ci` (format + lint), `lint-imports`, `check-db-access --strict`, the house-rule scripts (single component, colours, brand copies, no dialog inputs, radius) and `pre-commit run --all-files --hook-stage manual` (whitespace and end of file in check mode, YAML/JSON syntax, merge markers, debug statements, test file names). A commit made with `--no-verify` is caught there. Run `npm run lint` before reporting a change done. Dependency licences are checked in the Type sync job.

**Type sync (CI gate):**

```bash
turbo run codegen && git diff --exit-code    # Must pass — enforces Pydantic → TS sync
```

**Python dependencies (uv, hash-pinned, runtime/dev split via `pyproject.toml`):**

The root `pyproject.toml` is the human-authored *intent*: `[project].dependencies` are the 17 runtime floors (what the production Docker image needs), `[dependency-groups].dev` is dev-only tooling (`ruff`, `pytest`, `pytest-asyncio`, `psycopg2-binary`, `pre-commit`) — the PEP 735 group, deliberately not `[project.optional-dependencies]` since nothing consumes this repo as a published package (see `[tool.uv] package = false` and its comment in `pyproject.toml` for why it stays that way). Two hash-pinned locks are compiled from that one manifest — `backend/requirements.lock` (runtime only; the analogue of `package-lock.json`, and the **sole** install source for the Docker image) and `backend/requirements-dev.lock` (runtime + dev group, a strict superset; what CI's build/test/lint jobs and local dev install from). Never install straight from `pyproject.toml`; that re-resolves fresh on every run and is exactly the unreproducible-build bug the lock closed (a third-party release broke every branch's CI with no code change).

```bash
# Add or upgrade a dependency: edit the floor in pyproject.toml
# ([project].dependencies for runtime, [dependency-groups].dev for dev-only),
# then regenerate both locks and commit all three files together.
vim pyproject.toml
./backend/compile-lock.sh                    # Regenerates both backend/*.lock files (needs uv on PATH)
git add pyproject.toml backend/requirements.lock backend/requirements-dev.lock

# Install from a lock, with hash verification (what CI/Docker do) — pick the
# one you need: runtime-only (what the image installs) or the dev superset
# (what CI's build/test/lint jobs and `make install`/`make update` install):
uv pip sync --require-hashes backend/requirements.lock       # runtime only
uv pip sync --require-hashes backend/requirements-dev.lock   # + dev tooling
```

CI's "Lock sync" job (`.github/workflows/ci.yml`) regenerates both locks and fails the build if either differs from the committed one — the pip-side equivalent of `npm ci` failing on a lock/manifest mismatch. **Never hand-edit either `backend/requirements*.lock`** — both carry a generated-file header saying so. Bumping `ruff`'s version in `pyproject.toml`'s dev group does not change what the git commit hook formats with — pre-commit fetches its own `ruff` from the `ruff-pre-commit` GitHub repo at `.pre-commit-config.yaml`'s pinned `rev`, independently of this lock (which is what CI's `ruff check` and `ruff format --check` run), so the two must be bumped together by hand (each file carries a comment pointing at the other).

Every shipped dependency must carry a licence AGPL-3.0 can include: `scripts/check-licences.py` reads the licence of each package in `backend/requirements.lock` and each non-dev package in `package-lock.json`, and fails naming any it cannot allow or read (CI's Type sync job, against the runtime lock). CollHive is AGPL-3.0-only (decision 2026-12-10); a dependency under GPL-2.0-only, SSPL, BSL or a non-commercial licence cannot ship.

A scheduled weekly job to auto-refresh the locks (Dependabot-style, so pinning doesn't rot into a years-old tree) is a deliberate follow-up, not yet built.

## Architecture

### Surfaces

| Surface          | Stack                                       | Users                      |
| ---------------- | ------------------------------------------- | -------------------------- |
| Admin Portal     | Next.js 14+ App Router + Tailwind (hand-rolled components over `@collhive/brand` tokens) | Admins, platform engineers |
| Employee Chat    | Next.js web app (`apps/web`); desktop and mobile apps parked | All employees              |
| Backend          | FastAPI + PydanticAI + SQLAlchemy 2.0 async | (internal)                 |

### Supervisor-Subagent Pattern

The backend implements a two-tier agent hierarchy (re-keyed onto the persona's own tools — supersedes the earlier per-turn skill routing):

- **A turn goes to a persona (or, chained, to several in turn).** With ONE persona selected no Supervisor model call is made at all; with two or more the **Supervisor** (premium LLM, e.g. Claude Opus) only picks one — `route(persona_id)`, a closed enum over the live selection described by `personas.description` — or asks which (`clarify`). It never answers the employee: `answer_directly` and the post-run synthesis are gone. The chat-policy guard runs on the `guard` model list, else the turn's persona model (one persona selected, or an invoked skill's list), and on the `supervisor` list only when the turn has none — so a single-persona turn never calls the premium model. A conversation must select at least one persona (only the user's connected ones); there is no automatic mode across all personas.
- **Chained personas** (decision 2026-12-24) — with two or more personas selected, a turn may be answered by several in turn: after a persona's answer the Supervisor's model is asked (`done`, or `route` over the selected personas that have not answered yet) and the next persona runs as its own step, in its own bubble, under its own tool-call limits. The admin cap `system_config.chat_max_personas_per_turn` (default 3, 1 = off) and `CHAT_CHAIN_MAX_SECONDS` (no new step starts after 30 minutes of the turn) bound it; an invoked skill, one selected persona or a cap of 1 leave the turn exactly as one run. See ARCHITECTURE.md §Chained personas.
- **Persona Subagent** (`PersonaSubagent(persona_id, skill_id | None)`) — one run per step of the turn (one step unless chained), under the persona's model and prompt, registering every tool the persona attaches (`persona_servers`, read through `attached_tools_for_persona`) minus what the user's security profile denies or their own per-user tool view cannot see. Its own final text is the answer, streamed as `text_chunk` deltas while it is written (a tool round's text is held back to 120 characters, so only a longer preamble before a call streams and the final `response` replaces it; a consulted persona's text never streams; retry and the backup list stay available until the final answer starts streaming — a failed call walks the setting's expanded backup list, one attempt plus one retry each, skipping and tracing unusable ones; a final answer that then fails mid-stream is regenerated once, tools-free — a `stream_reset` frame discards the partial text, then the first usable backup (else the same model) writes it again from the calls already made); a run with no usable tool answers in one tools-free call.
- **A skill is invoked explicitly** — the composer's `/` picker puts `skill_id` on the turn, for that ONE turn: it runs under the first selected persona offering it (no Supervisor call even with several selected), with the persona's tools ∪ the skill's declared tools, the skill's `instructions` appended and its model override. A skill is never routed to, and has no routing text (`skills.routing_description` was dropped by migration 0117). An automation's pinned skill runs the same way (every automation, since migration 0118).
- Access and Identity Proxying are enforced in infrastructure code **before** any agent sees a tool call — never in prompts

### Database Schema (single-tenant PostgreSQL + Alembic)

No multi-tenancy, no `tenant_id` columns, no RLS. Models live in `backend/db/models/` grouped by domain:

| File               | Tables                                                                                                                             |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------- |
| `identity.py`      | `users` (`role`: `admin \| user` — no roles table; `usage_show_model` / `usage_show_tokens` / `usage_show_cost`: the three Show-usage boxes — migration 0200 replaced the three-value `usage_visibility`; `detail_level`: nullable `plain \| balanced \| technical`, NULL = not set — migration 0213)                                                                 |
| `security_profiles.py` | `security_profiles`, `security_profile_servers`, `security_profile_tools` (server/tool allow/deny lists + a chat policy; the skill list was dropped in 0109; `users.security_profile_id` points at one, nullable) |
| `configuration.py` | `skills` (`owner_user_id` + `owner_persona_id` set = an employee's personal skill on its home persona, never a `persona_skills` row — CHECK + two triggers, migration 0139), `skill_tools`, `mcp_servers` (`kind`: `native_mcp \| wrapper \| local \| environment \| service \| builtin` — `builtin` is the one code-defined built-in tools server, `service` is an admin-written tool service), `builtin_tool_settings` (a built-in tool's admin settings, keyed by the `BuiltinTool` enum), `tool_ask_settings` (migration 0177 — a tool's Ask / Don't ask override of the workspace default `system_config.ask_before_tool`; no row = Default), `user_tool_ask_grants` (migration 0193 — an employee's "Approve and don't ask again" for one tool, any arguments, until revoked; read by `decide_ask` only while their effective profile's `security_profiles.allow_dont_ask_again` allows it, and it never widens access) |
| `credentials.py`   | `oauth_tokens`, `llm_provider_credentials` (pgcrypto-encrypted as BYTEA), `user_mcp_tool_views` (an employee's own tool view of a per-user server; FK-cascaded from `oauth_tokens`) |
| `providers.py`     | `llm_providers`, `llm_models` (its retry policy: five settings plus `output_retries`), `model_chains`, `model_chain_members` (named, ordered model lists from Providers → Chains; models only, both FKs CASCADE) |
| `model_settings.py` | `persona_model_entries`, `persona_check_model_entries` (migration 0221 — the persona's Answer check list, same shape, may be empty = no check offered), `skill_model_entries`, `system_model_entries` (**one ordered list per model setting**, migration 0166 — each entry a model or a chain, entry 1 the first choice; the `personas.model_id`, `skills.subagent_model_id` and `system_config.*_model_id` columns are gone; owned by `backend/services/model_settings.py`) |
| `governance.py`    | `audit_tool_calls` (`answer_check_message_id`, migration 0221 — set in the INSERT on an Answer check's row; `prompt_improvement`, migration 0223 — true in the INSERT on an Improve-my-prompt row, which holds no text of the draft; attempt readers and the turn-shaped statistics skip both kinds, the spend statistics count them; its estimated-cost snapshot, `cost_usd` / `cost_partial` / `cost_details`, is written in the INSERT), `audit_trace_events`, `audit_admin_actions`, `audit_admin_action_resolutions` (append-only — no UPDATE/DELETE) |
| `tenant.py`        | `tenant_config`                                                                                                                    |
| `platform.py`      | `system_config` (`chat_max_personas_per_turn`, migration 0214 — the most personas that may answer one chat turn, default 3, 1 = chaining off; `automations_allow_writes`, migration 0198 — the workspace switch for write automations; `automation_approvals_backfilled_at` marks the one-time upgrade backfill), `bus_payloads` (a live chat frame too large for one bus notification, sealed with the owner's key and reaped after a few minutes), `chat_runners` (chat runner presence: id, `host:pid` label, heartbeat, slots in use, cap), `process_activity` (one row per process, overwritten every 5 s: its pool, who holds each connection, the model and tool calls in flight; ids and names only, never content) |
| `automations.py`   | `automation_blocks`, `automations` (a blueprint; `persona_id` — set exactly on an employee's own automation, which belongs to one persona), `automation_steps`, `automation_instances` (`display_name` — the employee's own name for an enabled admin blueprint, NULL = follow the blueprint; read as the effective name through `backend/services/automation_names.py`), `automation_instance_steps`, `automation_runs`, `automation_run_deliveries`, `automation_step_tool_approvals` (the owner's approval, keyed by the INSTANCE step since migration 0198, of a tool a step of their own automation - or of an enabler's instance of an admin blueprint, theirs alone - may call although it writes or asks before running; cleared when the step changes, and for a blueprint when an admin edits the step), `automation_run_states` (what ↻ Retry / Continue of a failed run need, encrypted with the owner's key, purged after 7 days; `automation_runs` gains `error_code`, `retry_of_run_id`, `continue_of_run_id`) |
| `personas.py`      | `personas` (own `enabled` flag; always admin-authored — the earlier private personas were retired, migration 0139), `persona_skills`, `persona_servers` (the MCP servers a persona attaches; `tool_names` NULL = all, following the manifest; what a persona's own run registers), `persona_automations`, `user_personas` — no skill groups (dropped by migration 0108) |
| `groups.py`        | `groups` (migration 0191 — an admin-managed set of users: display name unique case-insensitively, no slug; `security_profile_id` SET NULL, `profile_precedence` unique + deferrable (lower = higher precedence), `debug_enabled`, `usage_show_model` / `usage_show_tokens` / `usage_show_cost` (migration 0200), `detail_level` (migration 0213, nullable like the user's), `members_are_admins`), `group_members`, `group_personas` (both CASCADE; effective access is computed live in `backend/services/effective_access.py`, never copied onto the user; the admin API is `/api/admin/groups`, `backend/services/groups.py`, see ARCHITECTURE.md §Groups) |
| `environments.py`  | `sandbox_runners` (migration 0185 — the runners CollHive can use: URL, write-only token, CA, default, health; migration 0187: each runner's default and maximum sandbox size (CPUs, memory, `/work`) and its host's capacity, migration 0188: `dedicated` (GPU sandboxes only on such a runner), the GPUs it last reported, `execution_environments.gpu` (`none | any | nvidia | amd`) and the GPU a session got; `execution_environments.cpus` / `memory_mib` / `work_mib`, `services.cpus` (NULL = the runner's default) and the size recorded on sessions; `execution_environments.runner_id`, `services.runner_id`, and the runner recorded on sessions, service containers and builds), `execution_environments`, `environment_tools`, `environment_sessions` (one live session per conversation or automation run and environment), `environment_helpers` + `environment_session_helper_syncs` (the helper scripts the model keeps per user × persona × environment, encrypted with the owner's key; the environment's `helper_max_count` / `helper_max_bytes` limits; : `python_enabled` / `node_enabled`, the `pip_packages` / `npm_packages` lists and `allow_install_scripts` on `execution_environments`, frozen on `environment_builds` with the `installed` versions), migration 0189: `execution_environments.files`, pinned build-time files (url, sha256, path, unpack, strip_components), frozen on `environment_builds`; migration 0219: `execution_environments.network_allowlist` (TEXT[], NULL = the whole public web, else the only sites a sandbox with internet access may reach) and `environment_egress_refusals` (the hosts that list refused, per workspace, from the egress proxy's report); migration 0216: `execution_environments.helper_files` (JSONB, the workspace's text helper files `[{path, content, executable}]`, placed read-only at `/opt/collhive/definition/<path>`; frozen on `environment_builds.helper_files`; not the model's `environment_helpers` scripts); migration 0222: `execution_environments.settings` / `environment_builds.settings` (the declared settings, frozen on a build), `definition_setting_values` (an admin's ordinary values per workspace or service; a missing row is the default), `definition_setting_notices` (a value an update reset, shown once) and `environment_secrets` (a workspace's secret settings, pgcrypto, write-only, the same shape as `service_secrets`; one shared store, `backend/services/secret_store.py`); migration 0215: `environment_tools.live_view` (a declared tool shows the employee a live view while it runs) and `execution_environments.stream_max_fps` / `stream_max_frame_bytes` (its limits) (an execution environment is an `mcp_servers` row with `kind='environment'` plus these sidecars; the tool manifest is synthesised, see ARCHITECTURE §Execution Environments) |
| `services.py`      | `services` (the sidecar of an `mcp_servers` row with `kind='service'`: runtime `python \| node \| stdio_mcp` (migration 0181: an existing stdio MCP server run by CollHive's bridge, its source a launch spec), the code, packages, network allowlist and `network_access` (`none | allowlist | public_web`, migration 0184: `public_web` only with no credential and no secrets), call limits, `call_nproc` (threads per call, 64–512, migration 0186), `memory_mib` — the container's memory, which bounds concurrent calls at 320 MiB each, migration 0178; `lifecycle` `per_call \| per_user` with `session_idle_seconds` / `session_max_lifetime_seconds` / `max_warm_sessions`, migration 0182: a stdio MCP server kept open per employee, keyed by an HMAC of everything that shapes the process, the runner's generic process session), `service_revisions` (a frozen code version and the tools read from it; migration 0222: `settings`, the declaration the version froze, on it and on `services`; `number` per service; migration 0170), `service_secrets` (migration 0176 — named per-service secrets, encrypted, write-only). `services.published_revision_id` names the version employees call; the newest succeeded one is the draft, `definition_imports` (migration 0179 — where an environment or service was imported from: the definition id and version, the source URL (NULL = a file) and `source_id`, `action` `import | update` (migration 0180), each file's sha256, the revision created; insert-only), `definition_sources` (migration 0180 — admin-configured HTTPS sources of definitions: base URL, write-only encrypted token, the cached catalogue), `service_tool_settings` (migration 0181 — an admin's live per-tool settings of a stdio MCP service: enabled, `read_only` / `destructive` overrides, a description override; audited, not versioned; migration 0215: `live_view`, NULL = follow the definition, the one setting a code service has), `services.helper_files` / `service_revisions.helper_files` (migration 0216 — a code service's text helper files, versioned with the code and part of its `source_hash`, written beside the entry file; context API 6), `services.stream` / `service_revisions.stream` (migration 0215 — the definition's live view `{tools, kinds}`, the draft's and the copy frozen on a version) and `services.stream_max_fps` / `stream_max_frame_bytes` / `stream_daemon_safe` (migration 0215 — the live view's limits and the statement that no daemon feeds it), `service_containers` (one warm container per service revision and settings, `starting \| running \| ended`, its lease from `services.idle_timeout_seconds` / `max_lifetime_seconds`; migration 0175). Its image builds share `environment_builds`, whose FK now points at `mcp_servers.id` |
| `conversations.py` | `conversations` (`last_seen_message_id`: the seen marker behind the sidebar dots), `messages`, `message_attachments`, `conversation_personas` (the conversation's persona selection), `conversation_drafts` (one saved composer draft per conversation, encrypted with the owner's key; a send deletes it); `messages.turn_paused_at` / `messages.user_choices` (when a turn paused, and the employee's answers to `ask_user` questions, encrypted with the owner's key); `conversations.rolling_summary` / `summary_through_sequence` / `summary_marker_sequence` / `summary_updated_at` (the summary of older messages a call cannot carry, encrypted with the owner's key; the Studio Assistant's `admin_chat_conversations` has the first two, `backend/db/models/admin_chat.py`, whose `admin_chat_files`, migration 0183 — holds the files an admin attached in the Assistant or a tool produced, encrypted with the owner's key, token `<attachment:N>` per conversation, a download's `turn_id`, bytes dropped after 24 h); `messages.secret_items` / `secret_items_expires_at` (migration 0195 — the secrets a tool minted for the reveal box under the answer, sealed with the owner's key, never in the text, the trace or a frame; dropped on dismiss or after 24 h by the housekeeping pass); `messages.tool_results_compacted` (the answer's run replaced old tool results with stubs; drives the quiet note); `message_answer_checks` (migration 0221 — one row per answer: a claim while the Answer check's model runs, then its verdict sealed with the owner's key; FK-cascaded from the message and the user), `messages.chain_step` / `messages.chain_persona_id` (migration 0214 — which step of a chained turn a reply is, NULL on the first bubble, and the persona that wrote it; on a prompt, the step the attempt is running) |

### Type System (one-directional)

**Pydantic → OpenAPI → TypeScript** — strictly enforced, never reversed.

- `fastapi export-openapi` writes `packages/types/schema/openapi.json`
- `@hey-api/openapi-ts` generates TypeScript from that file
- Hand-authored types (AgentAction unions, Electron local state) go in `packages/types/index.ts`
- CI blocks merges if `turbo run codegen && git diff --exit-code` fails
- **Never hand-edit files under `packages/types/generated/`** — they are codegen output, silently overwritten on the next `turbo run codegen` (a hand-edit diverges *and* breaks the CI gate above). New types come from a backend Pydantic model (→ codegen) or `packages/types/index.ts`. If codegen can't run (e.g. no DB), note the gap explicitly rather than patching the generated file.

### Security Invariants

- **Access (RBAC) — the single gate** —  **a user may call a tool in a turn iff the persona whose run makes the call is one they are connected to (`user_personas`, or through a group — `group_personas`), enabled (`personas.enabled`) and usable by them, AND that persona attaches the tool (`persona_servers` — `tool_names` NULL through the current manifest, or the list) — or the employee invoked a skill (or an automation pinned one) that the persona offers (`persona_skills`; an employee's personal skill only by its home persona and only to its owner — dormant while they don't reach it), that skill is enabled and declares the tool — AND the user's security profile, if any (direct, else their highest-precedence group's), denies neither the tool's server nor the tool** (an employee's "Approve and don't ask again" grant, changes only whether the ask-before-running card appears; it never widens any of this) — a profile restricts MCP servers and tools (plus the chat policy), never a skill or a persona: it has no skill list (decision 2026-09-24, migration 0109) (deny wins; an allow list makes its kind a whitelist — servers profile-wide, tools per server, strict against manifest drift; no profile narrows nothing; admins are narrowed by their own profile like anyone — the role only opens the portal). Two functions in `backend.rbac.enforce`, sharing the profile half, at the access chokepoint before every tool call (`backend/agents/groups/base.py`): `check_tool_access(user, persona, tool, db, *, skill_id=None)` for a persona-attached tool (traced `tool_selected`) and `check_access(user, skill, db, *, tools)` for a skill-declared one (traced `skill_selected`) — both events emitted only AFTER the check; a profile refusal raises `ProfileDeniedError`, an `RBACDeniedError`. The subagent is never offered a profile-denied tool. The skill level — a user reaches a skill iff a connected, usable persona offers the enabled skill — is what `check_skill_access`/`get_accessible_skills`/`check_skills_dispatchable_batch` answer for listings and the `/` picker (not listed ⇒ not invocable — a skill with some or all tools denied is listed `restricted`) and `check_skill_dispatchable` for automation enable/visibility checks (refusals name the persona, never the skill). The Supervisor's choice set (two or more personas) and its fresh post-routing re-read are the live selection, an invoked skill must be offered by a live-selected persona (`skill_not_invocable` otherwise), and an automation's pinned skill must be offered by the ONE persona the step runs as — for an admin blueprint the one through which the owner reaches it (`check_persona_skill_dispatchable`), for the owner's own automation the automation's own persona (`automations.persona_id`, `_resolve_own_run_persona` in `backend/automations/graph_runner.py`) — none of them reads the profile; tools are checked per call. The same persona link governs admin automation blueprints (`persona_automations`): a user sees and may enable a published blueprint only when a connected, usable persona offers it (`_persona_scope.blueprints_offered_to` — the listing, `enable_blueprint`'s 409 naming the rule, never a skill), and an instance whose owner no longer reaches its blueprint is refused at run start like a lost pinned skill (`run_graph` → `status='error'`, the owner resumes once reconnected); the link also picks the persona every AI step runs as — the first, in the owner's picker order, through which they reach the blueprint — and that persona must offer each step's skill (refused at run start with `persona_does_not_offer_skill`, the owner told the persona only; attach, graph save and publish refuse, 422, an attached persona that does not; the admin list marks a blueprint that still misses it "Needs attention" — `persona_skill_readiness`). Every automation AI step runs as a persona with that persona's attached tools under the autonomy ceiling, its own model writing the output (a declared breaking change, migration 0118; no opt-in, no legacy path): an employee's own automation belongs to one persona (`automations.persona_id`, fixed at create) and runs every step as it — dormant, runs refused naming the persona, if its owner can no longer reach it; its skill steps may use that persona's shared skills plus the owner's own personal skills taught on it — the owner is that persona's connected user, so an automation never reaches more than the owner could in chat. Admin-control tools are not MCP tools and no profile gates them. There are no roles or role grants (dropped `roles`/`role_skill_assignments`/`role_chat_policies`): `users.role` is `admin | user` and only opens the admin portal (or membership of a group marked members-are-admins) (`get_admin_user` → 403 for `user`); there are no skill groups either. The earlier two-gate rule (group GRANT + per-skill GRANT/DENY precedence) and the earlier per-turn skill routing are superseded.
- **Identity Proxying** — each AI call decrypts the user's OAuth token from `oauth_tokens` and injects it into outbound MCP calls; never a shared service account.
- **Encrypted credentials** — `oauth_tokens.access_token`, `refresh_token`, and `llm_provider_credentials.api_key` stored as `BYTEA` via pgcrypto.
- **Append-only audit** — `audit_tool_calls`, `audit_trace_events`, `audit_admin_actions`, `audit_admin_action_resolutions` expose no ORM update/delete methods. Lifecycle state (e.g. draft → confirmed) is modelled as a second row in the resolutions table, never as a mutated `status` field.
- **Studio Assistant execution + confirm gate** — the Studio Assistant *executes* first-party **admin-control** tools (a closed, in-repo tool set — external MCP tools are prohibited), not just navigation/prefill AgentActions. Read-only tools run directly; every **mutating** tool is gated by a within-turn Approve/Decline confirm rendered in the admin panel (`run_admin_tool(confirmed, confirm_cb)`, over the `/ws/admin/agent` WebSocket) — decline **or** an `ADMIN_CONFIRM_TIMEOUT_SECONDS` timeout means the handler never runs. Safety is structural: the tool set is closed by construction (only registered admin tools dispatch), the socket admits only `users.role = 'admin'`, and dual audit records both what changed (`audit_admin_actions`) and what the assistant did (`audit_trace_events` actor=`admin_agent`, incl. the `ADMIN_CONFIRM` event). A tool field declared in `AdminTool.secret_args` (a secret value, a token, a credential) never reaches the trace, the card or the confirm frame, and is scrubbed from the debug payloads, the answer and the stored prompt after the turn. Supersedes the old draft-and-Save / navigation-prefill-only model.
- **Version enforcement** — `X-CollHive-App-Version` middleware returns `426` for stale native clients (the parked desktop app), triggering auto-update.

### Monorepo Layout (target state after Phase 0)

```
collhive/
├── turbo.json            # Pipeline: codegen → build → test → evals
├── Makefile              # dev, build, test, update
├── apps/
│   ├── admin/            # Admin Portal (Next.js)
│   └── web/              # Employee web chat (Next.js)
│   # desktop/ and mobile/ are parked until delivered (see "Native apps (parked)")
├── packages/
│   ├── chat-ui/          # Shared chat React components (web; desktop when it returns)
│   ├── chat-core/        # Shared chat engine/hooks + PlatformAdapter
│   ├── brand/            # Design tokens (CSS variables) + colors
│   ├── types/            # Generated + hand-authored types
│   └── api-client/       # Typed fetch wrappers
│   # NOTE: no shadcn/ui or @collhive/ui — apps/admin is hand-rolled Tailwind on brand tokens
├── backend/              # FastAPI + PydanticAI
│   ├── agents/
│   │   ├── supervisor.py
│   │   └── groups/       # PersonaSubagent (base.py)
│   ├── admin_agent/      # Separate agent for Admin Portal
│   ├── db/models/        # SQLAlchemy ORM (grouped by domain)
│   ├── rbac/enforce.py
│   ├── identity/         # OAuth token injection
│   ├── telemetry/        # Audit + trace writers
│   └── tests/
└── docs/
```

### No stored slugs

- **A record is identified by its id and labelled by its display name — never add a second, stored "internal name"/slug column.** Two names drift (an admin renames the label, the slug lies; the slug is typed once and never matches the UI), and every consumer then has to pick one. If a slug-like string is truly needed it is generated on the fly from the current display name — never stored, shown or accepted as input. `mcp_servers.name` was dropped under this rule (decision 2026-10-20); `skills.name` follows. New tables and create APIs take a display name only, unique case-insensitively when users must tell records apart. Logs and diagnostics print the id plus the current display name.

### Constants Convention

- **`backend/constants.py`** — app-level defaults (env var fallbacks, origins, timeouts). Import here when a value is used outside the DB layer.
- **`backend/db/constants.py`** — DB-layer constants: `StrEnum` classes for CHECK constraint values, `NOW` (`sa.text("now()")`), `sql_in()` helper, and connection URL defaults.

Never hardcode a default value inline in application code — put it in the appropriate constants file and import it.

For every environment variable define two constants and use both:

```python
ENV_FOO = "FOO"  # the env var key
DEFAULT_FOO = "some-default"  # the fallback value

value = env_str(ENV_FOO, DEFAULT_FOO)
```

**Read every env var only through `backend/constants.py`'s `env_str`/`env_int`/`env_float`/`env_bool` helpers — never a bare `os.environ.get(...)`/`os.environ[...]`. Empty (or whitespace-only) means unset.** Docker Compose's `${VAR:-default}` substitutes `default` when `VAR` is unset **or the empty string** — an unset `.env` var and one written as `VAR=` are indistinguishable to the container. A bare `os.environ.get(name, default)` does NOT reproduce that rule: it only substitutes `default` when `name` is entirely *absent*, so a present-but-empty value sails through as "the real value" and `int(os.environ.get("SETUP_TOKEN_TTL_HOURS", 24))` crashes with a bare `ValueError: invalid literal for int() with base 10: ''` before the app ever starts — a real production boot crash, the same "empty ≠ unset" trap class as the compose-defaulting gotcha. Use the helper matching the value's type; each treats absent/empty/whitespace-only as unset (falling back to *default*) and `env_int`/`env_float` raise a clear `ValueError` naming the offending variable on a non-empty value that fails to parse — e.g. `hours = env_int(ENV_SETUP_TOKEN_TTL_HOURS, DEFAULT_SETUP_TOKEN_TTL_HOURS)`.

Three kinds of deliberate exception exist — each stays a bare `os.environ.get(...)`, never routed through the helpers, and each is individually justified and allowlisted in `backend/tests/unit/test_no_bare_env_reads.py`, which statically scans all of `backend/` (outside `backend/tests/`) and fails on any bare `os.environ.get`/`os.getenv`/`os.environ[` read it finds that isn't in that allowlist:

1. **A validated closed-set enum** (`PROCESS_ROLE`, `WORKER_ROLES`, `BLOB_STORE`, `BUS_BACKEND`): an explicit empty string is validated — and rejected, with a clear message naming every valid option — rather than silently swapped for the default, since a blank value there is more likely an operator's typo than an intentional "use the default." See `backend/process_role.py::resolve_process_roles`, `backend/storage/__init__.py::resolve_blob_store` and `backend/bus/protocol.py::resolve_bus_backend`.
2. **A deliberately meaningful empty value** — the opposite reason: `CORS_ALLOW_ORIGINS` and `DEV_AUTH_TOKEN` are the two places in this codebase where an explicit `''` must NOT resolve to the same thing as unset. `docker-compose.prod.yml` always sends `CORS_ALLOW_ORIGINS=''` when an operator hasn't overridden it (`${CORS_ALLOW_ORIGINS:-}`), and `.env.example`'s own CORS_ALLOW_ORIGINS paragraph documents that as "an active choice ... fully replaces, not merges with" `DEFAULT_CORS_ALLOW_ORIGINS` — routing that read through `env_str` would silently widen the CORS allowlist on every existing production install on upgrade. See `backend/main.py::_resolve_cors_origins` and `backend/constants.py::dev_auth_token`.
3. **Not one of this app's own env vars at all** — inherited process environment rather than a config knob this repo defines a default for (`PATH` in `backend/api_wrappers/cli_transport.py`).

`backend/tests/unit/test_compose_env_passthrough.py` parses `docker-compose.prod.yml`'s env passthroughs and fails loudly, by name, if a new one is added with no registered handling (a real probe, the opposite-assertion bucket for a meaningful-empty var, or shell-only) — account for any new env var you wire into that compose file there.

Env var **names carry no product prefix** — use the bare descriptive name (`LOG_LEVEL`, not `COLLHIVE_LOG_LEVEL`; `PGCRYPTO_KEY`, not `COLLHIVE_PGCRYPTO_KEY`). The `ENV_`/`DEFAULT_` prefixes are on the Python constant identifiers, never on the env var string itself. Any product-prefixed var is an inconsistency to clean up. Watch for collisions with generic names (`ENV` may clash with deployment tooling — prefer `ENVIRONMENT`).

### Key Implementation Notes

- **No hardcoded model IDs anywhere** — all LLM references are UUIDs → `llm_models` table. Swapping models is a DB field update, no code change.
- **`GET /api/tenant/config` requires no auth** — branding must load before the SSO prompt.
- **The active-subagent badge shows the persona** — the `routed` frame carries the answering persona only (`persona_id`/`persona_name`/`persona_icon_url` — no skill id), read from the `personas` row; the gated `group_routed` trace row adds `reason` (`single_persona | routed | skill_invoked | chained`) and an invoked skill's id.
- **Detailed View toggle** — trace events are always produced; `tenant_config.detailed_view_mode` (`locked_on | default_on | default_off | locked_off`) controls rendering only.
