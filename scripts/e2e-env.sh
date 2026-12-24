#!/usr/bin/env bash
# Single source of truth for the `make e2e-up` / `e2e-down` / `e2e` targets'
# ports, database name and derived URLs -- sourced by scripts/e2e-up.sh,
# scripts/e2e-down.sh and scripts/e2e-run-suites.sh so the three targets can
# never compute a different default for the same thing.
#
# Defaults are picked to match what the harness itself already assumes when
# nothing overrides it:
#   - E2E_DB matches apps/admin/e2e/fixtures/db.ts's own `E2E_DB` fallback
#     ("collhive_e2e" -- see `process.env.E2E_DATABASE ?? "collhive_e2e"` there).
#   - the ports/URLs match apps/admin/playwright.config.ts and
#     apps/web/playwright.config.ts's own `E2E_BASE_URL`/
#     `E2E_BACKEND_URL` fallbacks (:3000 / :3001 / :8000).
#   - E2E_WEB_SESSION_SIGNING_KEY matches the literal
#     apps/admin/e2e/fixtures/db.ts's `DEFAULT_SIGNING_KEY` falls back to,
#     which apps/admin/e2e/globalSetup.ts's `checkSigningKeyMatches` verifies
#     the backend was started with.
#
# One backend + ONE database serves BOTH suites here, unlike the harnesses'
# own documented default of two separate databases (`collhive_e2e` /
# `collhive_e2e_chat`, see docs/claude-roles/CLAUDE-CODER.md) -- that split exists so
# independent/concurrent harness runs (e.g. two agents) don't stomp each
# other's single-row `system_config`. `make e2e` brings up one environment
# and runs the two suites sequentially against it, so sharing a database is
# safe and simpler; set E2E_DB to something else if you want the classic
# split (and pass a second database of your own to `test:e2e:web` by
# exporting E2E_DATABASE yourself before running it directly).
#
# Not set here: E2E_DATABASE. That is Playwright's own variable name (read
# by apps/admin/e2e/fixtures/db.ts and apps/web/playwright.config.ts);
# callers of this file export it explicitly as `E2E_DATABASE="$E2E_DB"`
# where needed (scripts/e2e-run-suites.sh) so it's obvious at the call site
# which name belongs to which layer.
#
# If you override E2E_BACKEND_URL to point somewhere
# other than `http://localhost:$E2E_BACKEND_PORT` WITHOUT also overriding
# E2E_BACKEND_PORT, `e2e-up.sh` still starts uvicorn on E2E_BACKEND_PORT
# (:8000 by default) while every URL handed to `wait_for`/the suites points
# at your override -- readiness waits on, and the suites talk to, a port
# nothing is bound to. Override E2E_BACKEND_PORT (and let E2E_BACKEND_URL
# derive from it) unless you specifically need a URL uvicorn itself isn't
# listening on (e.g. a reverse proxy in front of it).

# Postgres: nothing here assumes a local socket. Every client in the harness
# (createdb/psql in e2e-up.sh, the suites' psql fixtures, alembic, the backend
# via asyncpg) reads the standard PG* variables, so a database on TCP with a
# password is selected by exporting PGHOST / PGPORT / PGUSER / PGPASSWORD before
# calling the scripts; unset, they use the local socket as before. CI does this
# (.github/workflows/e2e.yml). The database URLs below deliberately carry no host.

# The attachment directory the backends and the chat worker write to. The
# backend's own default (/data/blobs) is the container's path and does not exist
# on a developer machine or a CI runner; exported so every child process
# (including the chat worker the web suite spawns) inherits it.
export BLOB_DIR="${BLOB_DIR:-$REPO_ROOT/.e2e/blobs}"

E2E_DB="${E2E_DB:-collhive_e2e}"
E2E_BACKEND_PORT="${E2E_BACKEND_PORT:-8000}"
# A SECOND backend process on the same database: the
# live bus lets a tab on one copy of the backend follow and stop a turn that
# runs on another, and apps/web/e2e/bus-two-backends.spec.ts drives exactly
# that. Same code, same database, its own port.
E2E_BACKEND2_PORT="${E2E_BACKEND2_PORT:-8001}"
# The first backend's PROCESS_ROLE. `all` (the default, and
# what every spec but one assumes) runs an in-process chat runner. `web` runs no
# chat turn at all: apps/web/e2e/runner-workers.spec.ts then starts its own
# separate `python -m backend.worker` (WORKER_ROLES=chat) and shows what a prompt
# does with and without it. The second backend is always `web`.
E2E_BACKEND_PROCESS_ROLE="${E2E_BACKEND_PROCESS_ROLE:-all}"
E2E_ADMIN_PORT="${E2E_ADMIN_PORT:-3000}"
E2E_WEB_PORT="${E2E_WEB_PORT:-3001}"
E2E_BACKEND_URL="${E2E_BACKEND_URL:-http://localhost:${E2E_BACKEND_PORT}}"
E2E_BACKEND2_URL="${E2E_BACKEND2_URL:-http://localhost:${E2E_BACKEND2_PORT}}"
E2E_ADMIN_URL="${E2E_ADMIN_URL:-http://localhost:${E2E_ADMIN_PORT}}"
E2E_WEB_URL="${E2E_WEB_URL:-http://localhost:${E2E_WEB_PORT}}"
E2E_WEB_SESSION_SIGNING_KEY="${E2E_WEB_SESSION_SIGNING_KEY:-e2e-dev-session-signing-key-not-for-production-use-only-local}"
E2E_DATABASE_URL="postgresql+asyncpg:///${E2E_DB}"

# Shared by e2e-up.sh (refuse to start over a foreign
# occupant; verify the process that bound the port after starting is
# actually ours) and e2e-down.sh (report who's holding a port instead of
# silently declaring "not running"/"stale" and exiting clean). Prints a
# short "pid N (comm)" description of whoever is LISTENing on $1 and
# returns 0, or prints nothing and returns 1 if nothing is listening there.
#
# Requires `ss` (iproute2) -- checked by e2e-up.sh's preflight. `ss`
# only reports a PID when run with permission to see it (same user, or
# root) -- when it can't, this still correctly reports SOMETHING is
# listening (return 0) but with an "unknown" pid/name rather than
# fabricating one.
port_owner_desc() {
  local port="$1" line pid comm
  line="$(ss -ltnp "sport = :${port}" 2>/dev/null | awk 'NR>1')"
  [ -z "$line" ] && return 1
  pid="$(echo "$line" | grep -oP 'pid=\K[0-9]+' | head -n1)"
  if [ -n "$pid" ]; then
    comm="$(echo "$line" | grep -oP '\(\("\K[^"]+' | head -n1)"
    echo "pid ${pid} (${comm:-unknown command})"
  else
    echo "an unknown process (run as the same user/root to see its pid)"
  fi
  return 0
}
