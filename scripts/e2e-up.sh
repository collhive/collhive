#!/usr/bin/env bash
# Brings up everything `npm run test:e2e` / `npm run test:e2e:web` need: the
# e2e database (created + migrated), a backend on the e2e port with the
# exact env docs/claude-roles/CLAUDE-CODER.md's "e2e (admin portal)" / "e2e (web)"
# sections document, and both apps/admin and apps/web built for
# production and started -- so the harness is `make e2e-up` plus the
# suites, instead of an operator copy-pasting five env-var blocks by hand
# (the bug this script exists to close: "database collhive_e2e does not
# exist" on a fresh machine, because nothing created or migrated it).
#
# This mirrors that recipe exactly -- read those docs/claude-roles/CLAUDE-CODER.md sections
# for *why* each env var/step exists; this script automates the same steps,
# it does not invent new ones. If the two ever disagree, one of them is
# stale; fix the doc, don't let this script and the doc drift apart.
#
# Not started here: a standalone mock-LLM server. `e2e/mock-llm/server.ts`
# is not a persistent service this harness needs running -- `npm run
# test:mock-llm` (chained automatically as each app's `pretest:e2e` before
# its Playwright run) only runs *that file's own* `node --test` unit suite,
# and the real per-run mock server is started ephemerally, in-process, by
# `apps/admin/e2e/fixtures/mockLlm.ts::startMockLlmServer` for the lifetime of
# one Playwright run, torn down in that run's own `restore()`. There is
# nothing for `make e2e-up` to start or stop on its behalf.
#
# Idempotent: safe to re-run. Each of the three services is skipped (with a
# message saying so) when its PID file names a still-alive process; the
# database is created only if missing; `alembic upgrade head` always runs
# regardless (a freshly-created database has no tables at all, and skipping
# this on a fresh DB fails every spec at once with `relation "roles" does
# not exist`).
#
# A port already occupied by something THIS SCRIPT did
# not start is refused up front (`refuse_if_port_foreign`), and every
# service is verified alive AND actually bound to its port right after
# starting (`verify_started`) -- before that fix, a foreign occupant made
# the child die `EADDRINUSE`, the dead PID got recorded as if it were ours,
# and `wait_for` below then happily succeeded against the FOREIGN server
# (e.g. `make dev`'s backend on :8000 against the real `collhive` database),
# so the suites' destructive create/delete fixtures ran against whatever
# that server was actually serving -- silently, with exit 0.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
# shellcheck source=./e2e-env.sh
source "$REPO_ROOT/scripts/e2e-env.sh"

E2E_DIR="$REPO_ROOT/.e2e"
mkdir -p "$E2E_DIR" "$BLOB_DIR"

NEXT_BIN="$REPO_ROOT/node_modules/.bin/next"

log() { echo "[e2e-up] $*"; }
err() { echo "[e2e-up] error: $*" >&2; }

# Every one of these is used below, unguarded, and each
# missing one produces a MISLEADING failure elsewhere rather than a message
# naming the actual problem -- a missing `jq` makes the dev_auth_enabled
# check below read as empty output, `!= "true"`, and print a flatly false
# "something else is on your port" diagnosis for a backend this script just
# confirmed it started; a missing `createdb`/`psql`/`ss` surfaces as bash's
# own "command not found" above this script's own `[e2e-up] error:` line.
for cmd in psql createdb curl jq ss; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    err "'$cmd' is not on PATH -- this harness needs psql+createdb (postgresql-client), curl, jq and ss (iproute2)."
    exit 1
  fi
done

is_running() {
  [ -f "$1" ] && kill -0 "$(cat "$1" 2>/dev/null)" 2>/dev/null
}

wait_for() {
  local url="$1" label="$2" timeout="${3:-90}" waited=0
  until curl -fsS -o /dev/null "$url" 2>/dev/null; do
    waited=$((waited + 1))
    if [ "$waited" -ge "$timeout" ]; then
      err "$label did not become reachable at $url within ${timeout}s"
      return 1
    fi
    sleep 1
  done
}

# Refuse to start over a port something else already
# owns. Only called from the "not already tracked as ours" branch below --
# `is_running` (our own PID file) is checked first and is the legitimate
# reuse path; this guards the OTHER case, where the PID file is absent or
# stale but a live foreign process already has the port.
refuse_if_port_foreign() {
  local port="$1" env_var="$2" owner
  if owner="$(port_owner_desc "$port")"; then
    err "port :${port} is in use by ${owner}, which this script did not start."
    err "Stop it, or set ${env_var} to a free port."
    exit 1
  fi
}

# Confirms the service actually survived startup AND
# that the port it claims is genuinely bound to the PID we just recorded --
# a foreign winner of an EADDRINUSE race is caught here even when our own
# child process (having lost the race) exits and `kill -0` alone wouldn't
# tell us why.
verify_started() {
  local pidfile="$1" port="$2" label="$3" logfile="$4" pid bound_pid
  sleep 1
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
    err "$label exited immediately after starting -- see $logfile"
    tail -n 40 "$logfile" >&2
    rm -f "$pidfile"
    exit 1
  fi
  bound_pid="$(ss -ltnp "sport = :${port}" 2>/dev/null | grep -oP 'pid=\K[0-9]+' | head -n1 || true)"
  if [ -n "$bound_pid" ] && [ "$bound_pid" != "$pid" ]; then
    err "port :${port} is bound by pid ${bound_pid}, not the $label this script just started (pid ${pid})."
    err "Something else won a race for this port -- stop it, or use a different port for $label."
    kill "$pid" 2>/dev/null || true
    rm -f "$pidfile"
    exit 1
  fi
}

# ---- 1. database: create if missing, always migrate ----
exists="$(psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '${E2E_DB}'" 2>/dev/null)"
if [ "$exists" = "1" ]; then
  log "database '${E2E_DB}' already exists"
else
  log "creating database '${E2E_DB}'"
  if ! createdb "${E2E_DB}"; then
    err "createdb ${E2E_DB} failed"
    exit 1
  fi
fi

log "migrating '${E2E_DB}' (alembic upgrade head -- always, not just on create)"
if ! DATABASE_URL="$E2E_DATABASE_URL" .venv/bin/python3 -m alembic upgrade head; then
  err "alembic upgrade head failed against ${E2E_DB}"
  exit 1
fi

# ---- 2. backend ----
if is_running "$E2E_DIR/backend.pid"; then
  log "backend already running (pid $(cat "$E2E_DIR/backend.pid")) on :${E2E_BACKEND_PORT}"
else
  refuse_if_port_foreign "$E2E_BACKEND_PORT" E2E_BACKEND_PORT
  log "starting backend on :${E2E_BACKEND_PORT} (db=${E2E_DB})"
  # MESSAGE_ENCRYPTION_KEY is deliberately OMITTED here so the dev default
  # (backend/constants.py::DEFAULT_MESSAGE_ENCRYPTION_KEY) applies -- the
  # manual recipe's `<32-byte-hex>` placeholder breaks when
  # copy-pasted in literally as if it were a real value. Leaving it unset
  # is the documented, correct way to run this harness locally.
  # PUSH_ALLOW_LOCAL_ENDPOINTS: the push-notifications spec subscribes a device whose push service
  # is a stub on 127.0.0.1; the backend refuses such an endpoint without it (and honours it only
  # when ENVIRONMENT is a development one).
  DATABASE_URL="$E2E_DATABASE_URL" \
  PROCESS_ROLE="$E2E_BACKEND_PROCESS_ROLE" \
  DEV_AUTH_BYPASS=true \
  PUBLIC_URL="$E2E_BACKEND_URL" \
  ENVIRONMENT=dev \
  PUSH_ALLOW_LOCAL_ENDPOINTS=true \
  PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod \
  WEB_SESSION_SIGNING_KEY="$E2E_WEB_SESSION_SIGNING_KEY" \
  nohup .venv/bin/python3 -m uvicorn backend.main:app --port "$E2E_BACKEND_PORT" \
    >"$E2E_DIR/backend.log" 2>&1 &
  echo $! >"$E2E_DIR/backend.pid"
  verify_started "$E2E_DIR/backend.pid" "$E2E_BACKEND_PORT" "backend" "$E2E_DIR/backend.log"
fi

log "waiting for backend..."
if ! wait_for "$E2E_BACKEND_URL/api/tenant/config" "the backend" 90; then
  tail -n 60 "$E2E_DIR/backend.log" >&2
  exit 1
fi

# Same check globalSetup.ts makes: a live-but-bypass-off backend fails every
# spec one at a time in a confusing way -- catch it here instead. With the
# port checks above, this should only fire for a REUSED already-running
# backend (idempotent re-run) that happens to have bypass off -- a fresh
# start always passes DEV_AUTH_BYPASS=true itself.
config_json="$(curl -fsS "$E2E_BACKEND_URL/api/tenant/config")"
if [ "$(echo "$config_json" | jq -r '.dev_auth_enabled')" != "true" ]; then
  err "the backend at $E2E_BACKEND_URL has DEV_AUTH_BYPASS off (dev_auth_enabled=false)."
  err "That backend was not started by this script (its PID file says otherwise, or none is tracked) -- stop it, or set E2E_BACKEND_PORT to a free port."
  exit 1
fi

# ---- 2b. the second backend: same code, same database ----
if is_running "$E2E_DIR/backend2.pid"; then
  log "second backend already running (pid $(cat "$E2E_DIR/backend2.pid")) on :${E2E_BACKEND2_PORT}"
else
  refuse_if_port_foreign "$E2E_BACKEND2_PORT" E2E_BACKEND2_PORT
  log "starting the second backend on :${E2E_BACKEND2_PORT} (db=${E2E_DB})"
  # PROCESS_ROLE=web: a thin copy that serves HTTP and chat only - the first
  # backend (`all`) runs the loops, as a second web replica would in production.
  DATABASE_URL="$E2E_DATABASE_URL" \
  PROCESS_ROLE=web \
  DEV_AUTH_BYPASS=true \
  PUBLIC_URL="$E2E_BACKEND_URL" \
  ENVIRONMENT=dev \
  PUSH_ALLOW_LOCAL_ENDPOINTS=true \
  PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod \
  WEB_SESSION_SIGNING_KEY="$E2E_WEB_SESSION_SIGNING_KEY" \
  nohup .venv/bin/python3 -m uvicorn backend.main:app --port "$E2E_BACKEND2_PORT" \
    >"$E2E_DIR/backend2.log" 2>&1 &
  echo $! >"$E2E_DIR/backend2.pid"
  verify_started "$E2E_DIR/backend2.pid" "$E2E_BACKEND2_PORT" "second backend" "$E2E_DIR/backend2.log"
fi

log "waiting for the second backend..."
if ! wait_for "$E2E_BACKEND2_URL/api/tenant/config" "the second backend" 90; then
  tail -n 60 "$E2E_DIR/backend2.log" >&2
  exit 1
fi

# ---- 3. admin portal (apps/admin, :3000 by default) ----
if is_running "$E2E_DIR/admin.pid"; then
  log "admin portal already running (pid $(cat "$E2E_DIR/admin.pid")) on :${E2E_ADMIN_PORT}"
else
  refuse_if_port_foreign "$E2E_ADMIN_PORT" E2E_ADMIN_PORT
  log "building admin portal (apps/admin)..."
  # BACKEND_URL must be identical on this build and the `next start` below --
  # next.config.ts's rewrites() bakes it into .next/routes-manifest.json at
  # BUILD time and next start never re-reads it (docs/claude-roles/CLAUDE-CODER.md's "e2e
  # (admin portal)" section documents this gotcha in full).
  if ! (cd apps/admin && BACKEND_URL="$E2E_BACKEND_URL" "$NEXT_BIN" build --webpack) \
    >"$E2E_DIR/admin-build.log" 2>&1; then
    err "admin portal build failed -- see $E2E_DIR/admin-build.log"
    tail -n 60 "$E2E_DIR/admin-build.log" >&2
    exit 1
  fi
  log "starting admin portal on :${E2E_ADMIN_PORT}"
  (
    cd apps/admin
    BACKEND_URL="$E2E_BACKEND_URL" nohup "$NEXT_BIN" start -p "$E2E_ADMIN_PORT" \
      >"$E2E_DIR/admin.log" 2>&1 &
    echo $! >"$E2E_DIR/admin.pid"
  )
  verify_started "$E2E_DIR/admin.pid" "$E2E_ADMIN_PORT" "admin portal" "$E2E_DIR/admin.log"
fi

log "waiting for admin portal..."
if ! wait_for "$E2E_ADMIN_URL" "the admin portal" 60; then
  tail -n 60 "$E2E_DIR/admin.log" >&2
  exit 1
fi

# ---- 4. employee web app (apps/web, :3001 by default) ----
if is_running "$E2E_DIR/web.pid"; then
  log "employee web app already running (pid $(cat "$E2E_DIR/web.pid")) on :${E2E_WEB_PORT}"
else
  refuse_if_port_foreign "$E2E_WEB_PORT" E2E_WEB_PORT
  log "building employee web app (apps/web)..."
  if ! (cd apps/web && BACKEND_URL="$E2E_BACKEND_URL" "$NEXT_BIN" build --webpack) \
    >"$E2E_DIR/web-build.log" 2>&1; then
    err "employee web app build failed -- see $E2E_DIR/web-build.log"
    tail -n 60 "$E2E_DIR/web-build.log" >&2
    exit 1
  fi
  log "starting employee web app on :${E2E_WEB_PORT}"
  (
    cd apps/web
    BACKEND_URL="$E2E_BACKEND_URL" nohup "$NEXT_BIN" start -p "$E2E_WEB_PORT" \
      >"$E2E_DIR/web.log" 2>&1 &
    echo $! >"$E2E_DIR/web.pid"
  )
  verify_started "$E2E_DIR/web.pid" "$E2E_WEB_PORT" "employee web app" "$E2E_DIR/web.log"
fi

log "waiting for employee web app..."
if ! wait_for "$E2E_WEB_URL" "the employee web app" 60; then
  tail -n 60 "$E2E_DIR/web.log" >&2
  exit 1
fi

cat <<SUMMARY

e2e environment is up:
  database:     ${E2E_DB}
  backend:      ${E2E_BACKEND_URL}   (pid $(cat "$E2E_DIR/backend.pid"), log ${E2E_DIR}/backend.log)
  backend #2:   ${E2E_BACKEND2_URL}   (pid $(cat "$E2E_DIR/backend2.pid"), log ${E2E_DIR}/backend2.log)
  admin portal: ${E2E_ADMIN_URL}   (pid $(cat "$E2E_DIR/admin.pid"), log ${E2E_DIR}/admin.log)
  employee web: ${E2E_WEB_URL}   (pid $(cat "$E2E_DIR/web.pid"), log ${E2E_DIR}/web.log)

Run the suites:
  E2E_DATABASE=${E2E_DB} E2E_BACKEND_URL=${E2E_BACKEND_URL} E2E_BASE_URL=${E2E_ADMIN_URL} E2E_WEB_URL=${E2E_WEB_URL} npm run test:e2e
  E2E_DATABASE=${E2E_DB} E2E_BACKEND_URL=${E2E_BACKEND_URL} E2E_BACKEND2_URL=${E2E_BACKEND2_URL} E2E_BASE_URL=${E2E_WEB_URL} npm run test:e2e:web
(or just \`make e2e\` to run both against this environment and tear it down after)

Tear down with: make e2e-down
SUMMARY
