# Running CollHive in development

The bare-metal `make dev` flow: everything you need to run the backend and the admin portal from source, with a local Postgres (`make dev-web-only` starts the employee web app too). This is for working **on** CollHive. To **run** CollHive, use the container flow in the [README](../../README.md) and [DEPLOYMENT.md](../../DEPLOYMENT.md) — the two flows read different env files (see "Which env file feeds which runtime" below).

Contributor and agent conventions live in [CLAUDE.md](../../CLAUDE.md) (and the per-role files under `docs/claude-roles/`); the as-built design is in [ARCHITECTURE.md](../../ARCHITECTURE.md).

## Prerequisites

| Tool | Version | Install |
|---|---|---|
| Node.js | 20+ | [nvm](https://github.com/nvm-sh/nvm) |
| Python | 3.12+ | [pyenv](https://github.com/pyenv/pyenv) |
| PostgreSQL | 15+ | `apt install postgresql` / [Postgres.app](https://postgresapp.com) |
| mkcert | any | `apt install mkcert` / `brew install mkcert` |
| uv | any | [astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/) |

## First-time setup

```bash
# 1. Install dependencies (Node + Python — the dev group, i.e. runtime deps
#    plus ruff/pytest/pre-commit — into ./.venv) and register the git
#    hooks. Python deps come from pyproject.toml via the
#    hash-pinned backend/requirements-dev.lock — never
#    install straight from pyproject.toml, which would re-resolve fresh.
make install
# equivalent to:
#   npm install
#   uv venv .venv
#   uv pip sync --require-hashes backend/requirements-dev.lock --python .venv/bin/python
#   .venv/bin/pre-commit install
#
# Install with uv, not plain pip: `pip install -r backend/requirements-dev.lock`
# refuses these hash-pinned locks, because pip treats a dependency's extras
# (e.g. `pydantic[email]` via fastmcp-slim) as unpinned requirements.
#
# `.venv/bin/pre-commit install` wires the git commit hook, which only
# FORMATS (ruff format and import order, biome format and import order, trailing whitespace,
# end of file): it rewrites files and never fails a commit on a rule.
# CI's required Lint job runs every check, formatting included, so a commit
# made with --no-verify is caught on the pull request:
#   npm run lint     every CI check over the whole repo (ruff, biome lint,
#                    import boundaries, the house rules, YAML/JSON syntax,
#                    merge markers, debug statements, test file names)
#   npm run format   every formatter over the whole repo
#   npm run fix      format, then the safe auto-fixes of lint findings
#                    (ruff check --fix, biome check --write)
# A push runs no tests: CI runs
# the full suites, and its required checks (Type sync, Lock sync, Build,
# Lint, JS tests, the backend Test job and the others) decide whether a pull
# request can merge. For a full local run use `make test`; it does not include
# `npm run typecheck:e2e`, the one CI check it leaves out.
#
# A clone that installed an earlier version of the hook has a
# `.git/hooks/pre-push` script left over. It finds no hooks for that stage
# and passes at once, and this removes it:
#   .venv/bin/pre-commit uninstall -t pre-push

# 2. Trust the local HTTPS CA (once per machine)
mkcert -install

# 3. Copy and configure backend env
cp backend/.env.dev.example backend/.env.dev
# Edit backend/.env.dev — at minimum set DEV_AUTH_BYPASS=true for local dev

# 4. Create and migrate the database
createdb collhive
alembic upgrade head
```


## Running in development

```bash
make dev          # FastAPI (port 8000) + Next.js admin portal (https://localhost:3000)
```

Or start each surface individually:

```bash
make dev-backend    # uvicorn --reload on :8000
make dev-admin-only # Next.js HTTPS on :3000
```

The admin portal runs on **HTTPS** in dev (`--experimental-https`). On first run Next.js generates a cert via mkcert — no browser warning if `mkcert -install` was run above.

### Dev auth bypass

To skip the OIDC flow locally, set in `backend/.env.dev`:

```bash
DEV_AUTH_BYPASS=true
```

Then visit `https://localhost:3000/admin/login` — the **Sign in as dev admin** button appears automatically when the backend has `DEV_AUTH_BYPASS=true`. No client-side env var is needed.

### Local accounts (bootstrap admin)

For a deployment with no OIDC provider (or to test local login instead of the dev bypass above), set in `backend/.env.dev` before the **first** boot:

```bash
BOOTSTRAP_ADMIN_EMAIL=admin@example.com
```

Start the backend — it creates the admin user and logs a one-time setup link at `INFO`:

```
BOOTSTRAP ADMIN SETUP LINK (one-time, use it to set the admin password): http://localhost:8000/admin/setup/<token> [email=admin@example.com]
```

Open that link (swap the host for your admin portal's own origin if it differs from `PUBLIC_URL`), set a password (12+ characters), then sign in at `/admin/login` with the email/password form. Missed the link, or need a fresh one? `python -m backend.cli bootstrap-admin --email admin@example.com` re-mints it (idempotent — safe to re-run). See [CLAUDE.md](../../CLAUDE.md#local-accounts) and [ARCHITECTURE.md](../../ARCHITECTURE.md#identity--local-accounts) for the full design.

Once you're signed in, **System → Identity & SSO** is where you go next: configure an OIDC issuer/client (if you want SSO at all — entirely optional, local accounts work standalone) under "Identity Provider (SSO)", and switch which login method(s) the tenant accepts under "Authentication" (`local | oidc | both`). Switching is guarded: you can't set `oidc` until both an issuer+client ID are configured AND an active bootstrap admin has set a password, and can't set `local` while it would leave no active local admin who has actually set a password — `both` is always safe. This is enforced end to end: setting `local` server-side refuses SSO sign-in itself, not just the button. The same setting is reachable from the Studio Assistant (`get_tenant_config` / `set_auth_sources`, confirm-gated).

### Which env file feeds which runtime

Two separate env files exist and each is read by a different runtime — set a var in the wrong one and it's invisible where you needed it. The source-run file is named `backend/.env.dev` so the name itself says which flow it belongs to:

- Root **`.env`** = compose/production. It (see `.env.example`) is read by `docker-compose` itself and is what the backend **container** sees in the Docker/production flow (`docker-compose.prod.yml`, [DEPLOYMENT.md](../../DEPLOYMENT.md)) — `backend/.env.dev` is not mounted into that container and has no effect on it.
- **`backend/.env.dev`** = source runs. It is auto-loaded (via `python-dotenv`) by the backend **process** whenever it's run from source — `make dev`/`make dev-backend`, a bare `uvicorn`. The test suite never reads it (`backend/tests/conftest.py`), so a local `DEV_AUTH_BYPASS=true` cannot change a test. This is the file `cp backend/.env.dev.example backend/.env.dev` above sets up, and where `DEV_AUTH_BYPASS=true` goes for local dev.

Either way, `DEV_AUTH_BYPASS=true` only takes effect when `ENVIRONMENT` is not `production`/`prod` in the **process's own environment** — the guard reads `os.environ` directly, after whichever file that runtime auto-loaded has already been merged into it (a plain shell export wins over either file, since both loaders use `override=False`). So a shell-exported `ENVIRONMENT=production` refuses the bypass exactly as a file-set one does, wherever `DEV_AUTH_BYPASS` itself came from — there's no cross-*file* mismatch to worry about within one process, only a cross-*runtime* one: set both vars in whichever file (or shell) the runtime you're starting actually reads, or it refuses to start with bypass enabled rather than silently booting with it off.

### Backend env vars

| Var | Default | Purpose |
|---|---|---|
| `DEV_AUTH_BYPASS` | `false` | Skip OIDC — never enable in production |
| `BOOTSTRAP_ADMIN_EMAIL` | (unset) | First-boot-only: create a local admin account and log its one-time setup link. See "Local accounts" above. |
| `DATABASE_URL` | `postgresql+asyncpg:///collhive` | Postgres connection URL |
| `CORS_ALLOW_ORIGINS` | `http://localhost:3000` | Comma-separated CORS allowlist |
| `LOG_DIR` | `backend/logs` | File log directory |
| `LOG_LEVEL` | `INFO` | Log level (`DEBUG` for verbose local logging) |

## Common tasks

```bash
make build        # Full build: codegen → Next.js build
make test         # Turbo tests + pytest
make update       # git pull + install + migrate + codegen + build

alembic upgrade head                      # Apply pending migrations
alembic revision --autogenerate -m "desc" # Create a new migration
alembic downgrade -1                      # Roll back one step

turbo run codegen                         # Regenerate TypeScript types from OpenAPI
```

## Running tests

The backend tests need their own database, never the one `make dev` uses. Create it once, with a role that may create databases (each parallel worker copies it), and export both URLs:

```bash
createdb collhive_test_a
export TEST_DATABASE_URL=postgresql+psycopg2:///collhive_test_a
export TEST_DATABASE_URL_ASYNC=postgresql+asyncpg:///collhive_test_a
```

A run without them stops at once and says so.

```bash
pytest -n auto --dist loadfile backend/tests/   # All backend tests, in parallel (what `make test` and CI run)
pytest backend/tests/                   # All backend tests, serially
pytest backend/tests/contracts/         # Schema contract tests (no DB needed)
pytest backend/tests/integration/       # Integration tests (require Postgres)
```

## Repository layout

```
apps/
  admin/            Admin Portal (Next.js 15)
  web/              Employee chat, browser (Next.js)
  desktop/          Employee Chatbox (Electron + React)
  mobile/           Employee chat, mobile (React Native / Expo)
packages/
  api-client/       Typed fetch wrappers (shared by every client)
  brand/            Design tokens + Tailwind preset (@collhive/brand)
  types/            Generated OpenAPI types + hand-authored unions
  chat-ui/          Shared chat React components (desktop + web)
  chat-core/        Shared chat engine/hooks + PlatformAdapter
backend/            FastAPI + PydanticAI + SQLAlchemy 2.0 async
ux-assets/          SVG mark, wordmark, icons, tray assets
```
