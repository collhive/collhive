#!/usr/bin/env bash
# collHive backend container entrypoint (see the "Custom command" section below).
#
# Runs pending migrations to completion BEFORE the app binds a port. Any
# migration failure must abort the container (never start a degraded app
# against an unmigrated schema) — `set -e` plus the explicit check below both
# guarantee a non-zero exit on failure.
set -euo pipefail

# DOMAIN and
# ADMIN_DOMAIN power Caddy's two site blocks (../Caddyfile) — when equal, Caddy
# crash-loops with "ambiguous site definition" while every OTHER container, including
# this one, reports healthy. collhive.sh update's own preflight (see there) catches this before an
# UPGRADE — but a fresh install that runs a bare `docker compose up` never runs collhive.sh
# at all, so that guard alone leaves a first-time misconfiguration to crash-loop Caddy
# silently. DOMAIN/ADMIN_DOMAIN are compose-level values (Caddy's own environment), not
# something this container is given any OTHER way to reconstruct (no admin-side URL is
# passed here) — so docker-compose.prod.yml passes both through explicitly, with an EMPTY
# default (never REQUIRED: a caddy-less "Replacing Caddy with an existing ingress"
# topology may leave ADMIN_DOMAIN unset, and that is not this container's problem to
# enforce). Runs before the PROCESS_ROLE branch below, so every mode (web/worker/all)
# catches it the same way, and normalises the same way collhive.sh update's own preflight does:
# lowercased via `tr` (not bash 4+'s `${var,,}` — no reason to assume this image's
# /bin/bash is >= 4) with a trailing root-zone dot stripped (DNS treats "a.com." and
# "a.com" as the same name).
domain_lc="$(printf '%s' "${DOMAIN:-}" | tr '[:upper:]' '[:lower:]')"
domain_lc="${domain_lc%.}"
admin_domain_lc="$(printf '%s' "${ADMIN_DOMAIN:-}" | tr '[:upper:]' '[:lower:]')"
admin_domain_lc="${admin_domain_lc%.}"
if [ -n "$domain_lc" ] && [ -n "$admin_domain_lc" ] && [ "$domain_lc" = "$admin_domain_lc" ]; then
    echo "[entrypoint] FATAL: DOMAIN and ADMIN_DOMAIN must be two different hostnames pointing at this host (e.g. chat.example.com and admin.example.com)." >&2
    exit 1
fi
# Sandbox runner: serves only its own API and has no
# database access. It never runs migrations (the backend service does) and
# never touches attachment blobs, so it skips both the blob-dir check and
# `alembic upgrade head` below.
if [ "${PROCESS_ROLE:-all}" = "sandbox-runner" ]; then
    if [ "$#" -gt 0 ]; then
        echo "[entrypoint] PROCESS_ROLE=sandbox-runner — skipping migrations and executing: $*"
        exec "$@"
    fi
    echo "[entrypoint] PROCESS_ROLE=sandbox-runner — skipping migrations and starting the"
    echo "[entrypoint] sandbox runner (python -m backend.sandbox_runner)..."
    exec python -m backend.sandbox_runner
fi
# Egress proxy (egress): the only way out of an
# internet-enabled sandbox. No database, no Docker, no blobs: like the
# sandbox runner it skips the blob-dir check and the migrations.
if [ "${PROCESS_ROLE:-all}" = "egress-proxy" ]; then
    if [ "$#" -gt 0 ]; then
        echo "[entrypoint] PROCESS_ROLE=egress-proxy — skipping migrations and executing: $*"
        exec "$@"
    fi
    echo "[entrypoint] PROCESS_ROLE=egress-proxy — skipping migrations and starting the"
    echo "[entrypoint] egress proxy (python -m backend.egress_proxy)..."
    exec python -m backend.egress_proxy
fi

# Attachment blob directory — the filesystem
# `BlobStore`'s root, checked BEFORE migrations and unconditionally (both
# the default/`web` path below AND `PROCESS_ROLE=worker`, which also needs
# write access — the reaper/delete wiring and the daily orphan sweep run
# there too). `docker-compose.prod.yml` bind-mounts the operator's
# `BLOB_DATA_PATH` (host-side; default `./data/blobs`) onto this SAME
# container path on every service that needs it — see DEPLOYMENT.md's
# "Process roles" opt-in split example. `backend.storage.FilesystemBlobStore`
# performs the identical check a second time in Python at `_check_blob_store`
# (defense in depth for a non-Docker install) — this shell-level check just
# fails fastest, before any Python import even happens, and can name the
# exact `chown` command using this container's OWN uid/gid (the Dockerfile's
# `USER collhive`, already in effect by the time this script runs).
BLOB_DIR="${BLOB_DIR:-/data/blobs}"
echo "[entrypoint] Checking attachment blob directory ($BLOB_DIR)..."
if ! mkdir -p "$BLOB_DIR" 2>/dev/null || ! [ -w "$BLOB_DIR" ]; then
    echo "[entrypoint] FATAL: $BLOB_DIR does not exist or is not writable by $(id -un) (uid=$(id -u) gid=$(id -g))." >&2
    echo "[entrypoint] Fix on the HOST (outside the container): chown -R $(id -u):$(id -g) <the bind-mounted BLOB_DATA_PATH directory>" >&2
    echo "[entrypoint] See DEPLOYMENT.md's Backups section." >&2
    exit 1
fi
echo "[entrypoint] Attachment blob directory OK."

# Custom command — branches on
# PROCESS_ROLE, NOT on whether a command was given. Skipping migrations
# whenever ANY command is supplied would skip them for exactly what
# DEPLOYMENT.md's own opt-in split block's `backend` service (still
# `PROCESS_ROLE=web`, plus a custom `command:` to add `--workers N`)
# supplies, so the one service that doc claims "runs the migrations"
# would silently stop doing so the moment an operator took that documented
# option. `PROCESS_ROLE=worker` is the ONLY case that should skip: a
# `worker` process is NOT the one that should run migrations — in a split
# deployment the `backend` service (PROCESS_ROLE=web or unset, regardless
# of its own command) is the one instance that runs `alembic upgrade
# head`, and `backend/worker.py`'s own startup WAITS/POLLS for the schema
# to reach head instead of racing it — running migrations again here
# would be redundant at best and, for two containers starting at once, a
# genuine race. Every OTHER command (including a custom uvicorn
# invocation under `PROCESS_ROLE=web`, or the shipped default with no
# command and no PROCESS_ROLE set at all, i.e. `all` mode) still migrates
# first.
if [ "${PROCESS_ROLE:-all}" = "worker" ]; then
    if [ "$#" -gt 0 ]; then
        echo "[entrypoint] PROCESS_ROLE=worker — skipping migrations (this instance waits"
        echo "[entrypoint] for the schema to reach head instead; see DEPLOYMENT.md) and"
        echo "[entrypoint] executing: $*"
        exec "$@"
    fi
    echo "[entrypoint] PROCESS_ROLE=worker — skipping migrations (this instance waits for"
    echo "[entrypoint] the schema to reach head instead; see DEPLOYMENT.md) and starting"
    echo "[entrypoint] the worker (python -m backend.worker)..."
    exec python -m backend.worker
fi

echo "[entrypoint] Running database migrations (alembic upgrade head)..."
if ! alembic upgrade head; then
    echo "[entrypoint] FATAL: alembic upgrade head failed. Refusing to start the application." >&2
    exit 1
fi
echo "[entrypoint] Migrations up to date."

if [ "$#" -gt 0 ]; then
    echo "[entrypoint] Custom command given — executing: $*"
    exec "$@"
fi

# Single worker by default — safe unconditionally in `all` mode (the shipped
# default: PROCESS_ROLE unset) and in split `web` mode UNLESS you also pass
# `--workers N` (see DEPLOYMENT.md's opt-in split block) now that the
# in-process automation scheduler + housekeeping loops (manifest refresher,
# four reapers) are role-gated rather than unconditional: `web`
# mode starts none of them, so N uvicorn workers no longer means N copies of
# each — that WAS the constraint documented here before the process roles (see
# DEPLOYMENT.md's former "One backend worker" section, now superseded).
# `all` mode (the shipped default) still starts every loop exactly once
# REGARDLESS of worker count via the housekeeping leader lock —
# but is not multi-worker-tested for that combination, so this script's own
# default command stays single-worker; --workers N is an explicit opt-in via
# a custom command (the branch above), not this default path.
#
# --proxy-headers --forwarded-allow-ips:
# without this, uvicorn's default trust list is loopback-only, so
# X-Forwarded-For from the shipped Caddy proxy is silently discarded and
# `request.client.host` — what the local-login rate limiter keys its
# per-IP bucket on (backend/auth/rate_limit.py) — is always Caddy's own
# container address. Every browser login then shares ONE bucket, and a
# handful of legitimate sign-ins can exhaust the whole deployment's login
# budget. FORWARDED_ALLOW_IPS defaults to loopback-only (matches uvicorn's
# own default, safe with no proxy in front); see DEPLOYMENT.md for what to
# set it to behind the shipped Caddy proxy.
FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-127.0.0.1}"
echo "[entrypoint] Starting uvicorn (single worker — see DEPLOYMENT.md; forwarded-allow-ips=${FORWARDED_ALLOW_IPS})..."
exec uvicorn backend.main:app --host 0.0.0.0 --port 8000 \
    --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS}"
