#!/usr/bin/env bash
# Runs the Playwright suites (both by default; `admin` or `web` runs one, as
# CI does) against the environment `make e2e-up` brought up, using the exact same defaults/overrides (scripts/e2e-env.sh). Used by
# `make e2e`; not meant to be run before `make e2e-up` (or without it having
# succeeded) -- it does not start or wait for anything itself.
#
# With both, runs the second even if the first one fails, and propagates the WORST
# (first non-zero) exit code -- so `make e2e`'s non-zero exit reliably means
# "at least one suite failed" rather than masking a first failure with a
# second suite's unrelated green run.
#
# Usage: e2e-run-suites.sh [admin|web|both]   (default: both)
# CI runs one suite per job (`admin` / `web`) against its own environment.
set -uo pipefail

suites="${1:-both}"
case "$suites" in
  admin | web | both) ;;
  *)
    echo "usage: $0 [admin|web|both]" >&2
    exit 2
    ;;
esac

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
# shellcheck source=./e2e-env.sh
source "$REPO_ROOT/scripts/e2e-env.sh"

# Playwright's own variable name (apps/admin/e2e/fixtures/db.ts,
# apps/web/playwright.config.ts) -- distinct from this file's E2E_DB,
# see e2e-env.sh's own header for why the two names stay separate.
export E2E_DATABASE="$E2E_DB"
export E2E_BACKEND_URL
export E2E_BACKEND2_URL
# `E2E_DATABASE`/`E2E_BACKEND_URL` are re-exported above
# for symmetry with what `fixtures/db.ts` and both `playwright.config.ts`
# files read -- this one was missing, which happened to be harmless only
# because a caller who overrides E2E_WEB_SESSION_SIGNING_KEY necessarily
# already exported it themselves. Exporting it here too means this script
# never silently drops an override a caller passed as a plain shell
# variable rather than an explicit `export`.
export E2E_WEB_SESSION_SIGNING_KEY
# E2E_WEB_URL (formerly E2E_CHAT_URL)
# is derived by e2e-env.sh above as a plain shell variable, not exported --
# without exporting it here too, the `npm run test:e2e:web` child process
# below never sees an override and admin-users.spec.ts silently
# falls back to its own :3001 default, which only happens to match on
# default ports (for the reproduction on non-default ports).
export E2E_WEB_URL

result=0

if [ "$suites" != "web" ]; then
  echo "[e2e] running admin portal suite (npm run test:e2e)"
  E2E_BASE_URL="$E2E_ADMIN_URL" npm run test:e2e || result=$?
fi

if [ "$suites" != "admin" ]; then
  echo "[e2e] running web suite (npm run test:e2e:web)"
  E2E_BASE_URL="$E2E_WEB_URL" npm run test:e2e:web || { web_result=$?; [ "$result" -eq 0 ] && result=$web_result; }
fi

exit "$result"
