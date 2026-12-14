#!/usr/bin/env bash
# Stops what `make e2e-up` started, via its own PID files under .e2e/ --
# the database is left in place (make e2e-up is safe to run again against
# the same data; drop it yourself with `dropdb <name>` for a clean slate).
#
# A missing/stale PID file used to be reported as
# "not running"/"stale" unconditionally, even when a LIVE process (possibly
# the very server e2e-up thought it started, if a foreign occupant won an
# EADDRINUSE race and clobbered the PID file -- see e2e-up.sh's port-check comment)
# is still bound to that port. This now checks the port itself in both
# cases and names who's holding it, instead of silently exiting 0 as if
# everything were clean.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
# shellcheck source=./e2e-env.sh
source "$REPO_ROOT/scripts/e2e-env.sh"

E2E_DIR="$REPO_ROOT/.e2e"

log() { echo "[e2e-down] $*"; }

stop_one() {
  local name="$1" pidfile="$2" port="$3" owner
  if [ ! -f "$pidfile" ]; then
    if owner="$(port_owner_desc "$port")"; then
      log "$name: no pid file, but :${port} is in use by ${owner} -- not this script's process, leaving it alone"
    else
      log "$name: not running (no pid file)"
    fi
    return
  fi
  local pid
  pid="$(cat "$pidfile")"
  if kill -0 "$pid" 2>/dev/null; then
    log "stopping $name (pid $pid)"
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    if kill -0 "$pid" 2>/dev/null; then
      log "$name (pid $pid) still alive after SIGTERM, sending SIGKILL"
      kill -9 "$pid" 2>/dev/null
    fi
  else
    if owner="$(port_owner_desc "$port")"; then
      log "$name: pid file ($pid) is stale (that process is gone), but :${port} is NOW in use by ${owner} -- NOT this script's process; leaving it alone. Investigate if this is unexpected."
    else
      log "$name: pid file present but pid $pid is not running (stale)"
    fi
  fi
  rm -f "$pidfile"
}

stop_one "employee web app" "$E2E_DIR/web.pid" "$E2E_WEB_PORT"
stop_one "admin portal" "$E2E_DIR/admin.pid" "$E2E_ADMIN_PORT"
stop_one "second backend" "$E2E_DIR/backend2.pid" "$E2E_BACKEND2_PORT"
stop_one "backend" "$E2E_DIR/backend.pid" "$E2E_BACKEND_PORT"

log "database left in place -- drop it yourself if you want a clean slate (dropdb <name>)"
