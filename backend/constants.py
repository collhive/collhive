# Application-level defaults — all overridable via environment variables.

from __future__ import annotations

import os
from enum import StrEnum
from typing import overload

# ---------------------------------------------------------------------------
# Env var helpers — read EVERY env var in this codebase through
# one of these four, never a bare `os.environ.get(...)`.
#
# The bug this closes: Docker Compose's `${VAR:-default}` substitutes
# `default` when `VAR` is unset *OR* the empty string — from the container's
# point of view, an unset `.env` var and one set to `VAR=` are
# indistinguishable, both become `VAR=` in the `environment:` block Compose
# hands the process. `os.environ.get(name, default)` does NOT reproduce that
# rule: it only substitutes `default` when `name` is entirely ABSENT from
# `os.environ` — a present-but-empty value sails straight through as "the
# real value". `int(os.environ.get("SETUP_TOKEN_TTL_HOURS", 24))` crashed
# production boot exactly this way: compose passed
# `SETUP_TOKEN_TTL_HOURS: ${SETUP_TOKEN_TTL_HOURS:-}` through as `''` with
# the var unset in `.env`, and `int('')` raised `ValueError` before the app
# ever started. Same class of trap as the "leave it blank" advice.
#
# These four helpers treat an absent, empty, or whitespace-only value as
# UNSET uniformly, so every env read in this codebase agrees with compose's
# own defaulting rule and a `${VAR:-}` passthrough can never crash a read
# that has a real default.
# ---------------------------------------------------------------------------


@overload
def env_str(name: str, default: str) -> str: ...
@overload
def env_str(name: str, default: None) -> str | None: ...
def env_str(name: str, default: str | None = "") -> str | None:
    """Read a string env var; an absent/empty/whitespace-only value is
    treated as unset and returns *default* unchanged (not stripped —
    *default* may itself be deliberately blank, e.g. "no compat origin
    configured").

    The real (non-empty, non-whitespace-only) value is returned UNSTRIPPED —
    a caller that needs it stripped (most string env vars in this file
    already did their own `.strip()`) still strips it itself.

    Two overloads so a `str` *default* narrows the
    return type to `str` — every real call site passes a `str` default and
    immediately chains `.upper()`/`.strip()`/`.encode()`/etc. on the
    result, which a strict type checker otherwise flags on the
    `str | None` union; only the handful of call sites that pass `None`
    (a genuinely optional value with no string fallback, e.g.
    `ADMIN_PORTAL_ORIGIN`) get `str | None` back.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw


def env_int(name: str, default: int) -> int:
    """`env_str` + `int()`. Absent/empty/whitespace-only -> *default*.

    Raises `ValueError` naming *name* and the offending raw value on a
    non-empty value that is not a valid integer.
    """
    raw = env_str(name, None)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{name}={raw!r} is not a valid integer -- set it to a whole "
            f"number, or leave it unset/empty to use the default ({default!r})."
        ) from exc


def env_float(name: str, default: float) -> float:
    """`env_str` + `float()`. Absent/empty/whitespace-only -> *default*.

    Raises `ValueError` naming *name* and the offending raw value on a
    non-empty value that is not a valid number.
    """
    raw = env_str(name, None)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(
            f"{name}={raw!r} is not a valid number -- set it to a number, "
            f"or leave it unset/empty to use the default ({default!r})."
        ) from exc


def env_bool(name: str, default: bool) -> bool:
    """Absent/empty/whitespace-only -> *default*. Otherwise, ONLY the
    literal string "true" (case-insensitive, surrounding whitespace
    ignored) is truthy — mirrors every existing
    `os.environ.get(X, "false").lower() == "true"` boolean read in this
    codebase; anything else (including "false", "0", "no") is falsy.
    """
    raw = env_str(name, None)
    if raw is None:
        return default
    return raw.strip().lower() == "true"


ENV_ADMIN_PORTAL_ORIGIN = "ADMIN_PORTAL_ORIGIN"
DEFAULT_ADMIN_PORTAL_ORIGIN = "http://localhost:3000"

# OIDC seed/backfill env vars — these are FIRST-BOOT SEED ONLY (like PUBLIC_URL).
# After the first boot, OIDC configuration is read exclusively from tenant_config
# (DB) and these env vars are ignored at runtime.
# OIDC_JWKS_URI is deprecated — JWKS URI is now derived via discovery; ignored.
ENV_OIDC_ISSUER = "OIDC_ISSUER"
ENV_OIDC_CLIENT_ID = "OIDC_CLIENT_ID"
ENV_OIDC_JWKS_URI = "OIDC_JWKS_URI"  # deprecated: derived via discovery; seed-time ignored
ENV_OIDC_AUDIENCE = "OIDC_AUDIENCE"

ENV_PGCRYPTO_KEY = "PGCRYPTO_KEY"
DEFAULT_PGCRYPTO_KEY = "dev-pgcrypto-key-change-in-prod"

# Logging — env-driven log directory and level.
ENV_LOG_DIR = "LOG_DIR"
DEFAULT_LOG_DIR = "backend/logs"
ENV_LOG_LEVEL = "LOG_LEVEL"
# INFO is the safe production-leaning default. Set LOG_LEVEL=DEBUG in your
# local backend/.env.dev when you actually need verbose logging during development.
DEFAULT_LOG_LEVEL = "INFO"
# Opt-in body capture on 4xx/5xx responses. Bodies often contain credentials or
# PII — never leave enabled in production for extended periods.
ENV_LOG_REQUEST_BODIES = "LOG_REQUEST_BODIES"
DEFAULT_LOG_REQUEST_BODIES = False

# CORS — comma-separated list of allowed origins for direct browser-to-backend
# calls. Currently dormant: the admin portal proxies via Next.js rewrites
# (apps/admin/next.config.ts) and Electron proxies REST via its main process —
# neither exercises this allowlist. It becomes load-bearing the first time a
# customer ships a browser-based surface (custom dashboard, status page, JS SDK
# embed) against the backend; operators add their origin via the env var.
# Dev-server scheme is HTTPS via `next dev --experimental-https`, so the default
# uses https — keep them aligned if you change either.
ENV_CORS_ALLOW_ORIGINS = "CORS_ALLOW_ORIGINS"
DEFAULT_CORS_ALLOW_ORIGINS = (
    "https://localhost:3000,https://localhost:3001,http://localhost:5173,file://"
)

# Employee web app session cookie signing key.
# HMAC-SHA256 key for the collhive_web_session cookie (see
# backend/auth/session.py).
# Provide 32+ random bytes in production. Dev default is insecure — never use in prod.
ENV_WEB_SESSION_SIGNING_KEY = "WEB_SESSION_SIGNING_KEY"
DEFAULT_WEB_SESSION_SIGNING_KEY = "dev-web-session-key-change-in-prod"

# Employee web app origin — used when apps/web is on a separate origin from
# the backend. Added to the CORS allowlist and used as the post-login
# redirect target. Leave unset for same-origin / same-site deployments
# (e.g. production behind a single domain).
ENV_WEB_ALLOWED_ORIGIN = "WEB_ALLOWED_ORIGIN"
DEFAULT_WEB_ALLOWED_ORIGIN = ""


def resolve_web_allowed_origin() -> str:
    """Read the employee web app's allowed origin from WEB_ALLOWED_ORIGIN."""
    return env_str(ENV_WEB_ALLOWED_ORIGIN, DEFAULT_WEB_ALLOWED_ORIGIN).strip()


# Dev auth bypass — never enable in production.
ENV_DEV_AUTH_BYPASS = "DEV_AUTH_BYPASS"
DEFAULT_DEV_AUTH_BYPASS = False
ENV_DEV_AUTH_EMAIL = "DEV_AUTH_EMAIL"
DEFAULT_DEV_AUTH_EMAIL = "dev@collhive.local"
ENV_DEV_AUTH_TOKEN = "DEV_AUTH_TOKEN"
DEFAULT_DEV_AUTH_TOKEN = "dev"


def dev_auth_token() -> str:
    """The bearer token DEV_AUTH_BYPASS activation compares an incoming
    credential against.

    Deliberately NOT routed through env_str — unlike DEV_AUTH_BYPASS's own env_bool read (where
    empty
    correctly means "unset, use the default false"), an explicitly-blanked
    DEV_AUTH_TOKEN is a MEANINGFUL value: an operator who sets
    `DEV_AUTH_TOKEN=` is very likely intentionally disabling the
    well-known "dev" token as the thing that activates bypass on their
    backend. Only a truly ABSENT var falls back to DEFAULT_DEV_AUTH_TOKEN
    here — an explicit `''` stays `''`, which no real bearer token can
    ever equal, exactly like `os.environ.get(name, default)`'s original
    absent-only fallback (same "meaningful empty" shape as
    `backend.main._resolve_cors_origins`'s CORS_ALLOW_ORIGINS exception,
    for the same underlying reason: this repo's dev-only "false"/"dev"
    security-relevant defaults must never let a blank value silently
    resurrect them).

    Only reachable at all when DEV_AUTH_BYPASS=true, which
    `backend.main._check_dev_bypass_safety` already hard-refuses to start
    with in production — this is defense in depth for dev/staging, not a
    production gate.
    """
    return os.environ.get(ENV_DEV_AUTH_TOKEN, DEFAULT_DEV_AUTH_TOKEN)


# Production environment detection — used by the dev bypass guard and public_url validation.
ENV_ENVIRONMENT = "ENVIRONMENT"
# What `GET /api/admin/system/version` reports as the environment when
# ENVIRONMENT is unset or empty.
DEFAULT_ENVIRONMENT_LABEL = "development"

# The running version: baked into the image by backend/Dockerfile
# build args (release-qa.yml), exported by `make dev` for RELEASE_COMMIT. Unset
# or empty = unknown. Parsed once at startup by backend/services/release_info.py.
ENV_RELEASE_VERSION = "RELEASE_VERSION"
DEFAULT_RELEASE_VERSION = ""
ENV_RELEASE_COMMIT = "RELEASE_COMMIT"
DEFAULT_RELEASE_COMMIT = ""
ENV_RELEASE_BUILT_AT = "RELEASE_BUILT_AT"
DEFAULT_RELEASE_BUILT_AT = ""

# Public-facing URL of this deployment. Required on first boot — seeds
# tenant_config.public_url. No default: operators must supply this value.
ENV_PUBLIC_URL = "PUBLIC_URL"

# Startup DB reachability + migration-head probe. Run at the very
# top of `lifespan`, before seed_all()/any background task, so an unreachable
# or unmigrated database fails with one clear CRITICAL log line instead of a
# traceback storm (one from seed_all(), then one per tick from every
# background loop, all of which start regardless).
# Per-attempt `SELECT 1` timeout, in seconds.
ENV_DB_STARTUP_TIMEOUT_SECONDS = "DB_STARTUP_TIMEOUT_SECONDS"
DEFAULT_DB_STARTUP_TIMEOUT_SECONDS = 5.0
# Total connection attempts (not "retries after the first" — the first attempt
# counts), with capped exponential backoff between them, so a container that
# starts a beat before its Postgres still comes up cleanly.
ENV_DB_STARTUP_RETRIES = "DB_STARTUP_RETRIES"
DEFAULT_DB_STARTUP_RETRIES = 5

# `backend/worker.py`'s own "wait for the schema to reach head" retry loop
# — DELIBERATELY separate
# from `DB_STARTUP_RETRIES`/`DB_STARTUP_TIMEOUT_SECONDS` above, which cap
# the reachability probe's own retry (a `SELECT 1`, seconds not minutes).
# Reusing those two for the "wait out the backend entrypoint's
# `alembic upgrade head`" loop too, as the first cut did, capped
# that wait at DB_STARTUP_RETRIES (5) x DB_STARTUP_TIMEOUT_SECONDS (5s) =
# 20s — routinely too short for a fresh install applying ~100 migrations,
# which then CRITICALs and exits (converging only by crash-loop under
# `restart: unless-stopped`, not by actually waiting). Default here: 60
# attempts x 5s poll = up to 5 minutes, generous for a fresh install; raise
# `WORKER_SCHEMA_WAIT_RETRIES` further for an unusually large migration
# history, or `WORKER_SCHEMA_WAIT_POLL_SECONDS` to poll less eagerly.
ENV_WORKER_SCHEMA_WAIT_RETRIES = "WORKER_SCHEMA_WAIT_RETRIES"
DEFAULT_WORKER_SCHEMA_WAIT_RETRIES = 60
ENV_WORKER_SCHEMA_WAIT_POLL_SECONDS = "WORKER_SCHEMA_WAIT_POLL_SECONDS"
DEFAULT_WORKER_SCHEMA_WAIT_POLL_SECONDS = 5.0

# Per-user conversation message encryption key.
# Master key from which per-user DEKs are derived via HKDF-SHA256.
# Provide 32+ random bytes in production (e.g. openssl rand -hex 32).
# Dev default is insecure — never use in production.
# Rotating this value invalidates ALL stored conversation messages.
ENV_MESSAGE_ENCRYPTION_KEY = "MESSAGE_ENCRYPTION_KEY"
DEFAULT_MESSAGE_ENCRYPTION_KEY = "dev-message-encryption-key-change-in-prod"

# Attachment blob storage backend (flipped to
# filesystem-default). Selects which `BlobStore` implementation
# `backend.storage.get_blob_store()` resolves to for NEW attachment writes —
# resolved once at process startup and cached, same "unknown value refuses
# to boot" posture as `PROCESS_ROLE` (`backend/process_role.py`; see
# `backend/storage/__init__.py`'s `resolve_blob_store`/`BlobStoreConfigError`
# and `backend/main.py`'s `_check_blob_store`). Valid values are
# `backend.db.constants.StorageBackend` — `filesystem` (under `BLOB_DIR`
# below) is the default and the only backend `get_blob_store()` will resolve
# to out of the box; `s3` is recognized by the enum/migration CHECK but
# has no implementation yet and refuses to boot. **`postgres` is no longer a
# valid WRITE backend any more** — `get_blob_store()` refuses to boot with
# `BLOB_STORE=postgres` (the "transition dropped" decision,
# 2026-09-16: no migration CLI, no background mover). This does not affect
# reading rows written before this release — `get_blob_store_for_backend()`
# (used by the dual-read path, keyed off each row's own `storage_backend`
# column, never this process-wide value) still returns a working
# `PostgresBlobStore` for `postgres` rows; see ARCHITECTURE.md's "Attachment
# storage" section.
ENV_BLOB_STORE = "BLOB_STORE"
DEFAULT_BLOB_STORE = "filesystem"

# The on-disk directory `FilesystemBlobStore` writes
# ciphertext under — the FIXED container-side path, not itself operator-
# configurable, and identical by convention across every deployment shape.
# the locked decision (2026-09-16): `docker-compose.prod.yml` mounts it as
# a BIND MOUNT, not a named volume — `${BLOB_DATA_PATH:-./data/blobs}:
# /data/blobs` — because media is the part that grows and the part
# operators back up with their own tools (the same split Immich/Paperless/
# Nextcloud use: small state in named volumes, large media on a visible
# host path); a bare-metal/non-Docker install may point this at any
# writable path directly instead. `BLOB_DATA_PATH` (optional, HOST-side
# only) overrides where on the host that data lands — it is a compose-only
# concept with no backend constant of its own; `BLOB_DIR` itself never
# changes. Checked for existence + writability at startup
# (`FilesystemBlobStore.__init__`, via `backend.main._check_blob_store` /
# `backend.worker._check_blob_store`) — refuses to boot with a `chown` hint
# rather than degrading silently. Backups become "`pg_dump` + the
# `BLOB_DATA_PATH` directory" — see DEPLOYMENT.md's "Backups" section. The
# value below is the CONTAINER path baked into the compose mount target —
# do not change it without updating that mount to match.
ENV_BLOB_DIR = "BLOB_DIR"
DEFAULT_BLOB_DIR = "/data/blobs"

# Grace period (seconds) the daily orphan-blob sweep (`backend.housekeeping`)
# waits before deleting a file under `BLOB_DIR` that has
# no `message_attachments` row referencing its key — long enough that an
# attachment mid-upload (row not committed yet, or committed in a
# transaction not yet visible) is never mistaken for an orphan. Default 24h.
ENV_ORPHAN_BLOB_GRACE_SECONDS = "ORPHAN_BLOB_GRACE_SECONDS"
DEFAULT_ORPHAN_BLOB_GRACE_SECONDS = 86_400

# CLI subprocess sandboxing.
# Comma-separated absolute paths that admins may register as CLI wrapper binaries.
# Empty / unset = no restriction (operator's trust call).
ENV_CLI_BINARY_ALLOWLIST = "CLI_BINARY_ALLOWLIST"
DEFAULT_CLI_BINARY_ALLOWLIST = ""

# Working directory used for all CLI wrapper subprocess calls.
# Isolated from CollHive's own working directory.
CLI_WRAPPER_CWD = "/tmp/collhive-wrapper-cwd"

# Hard ceiling on subprocess stdout captured per dispatch call (bytes).
CLI_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MB
CLI_MAX_STDERR_RETAIN_BYTES = 64 * 1024  # stderr kept for the error excerpt; the rest is drained
CLI_KILL_REAP_TIMEOUT_SECONDS = 2.0  # max wait for a killed CLI's pipes to close
CLI_READ_CHUNK_BYTES = 64 * 1024  # one read from a CLI pipe

# Local MCP servers run on an employee's own machine, through the desktop app.
# The desktop app is parked until it is delivered (decision 2026-12-10), so no
# one could use a new local server: Studio hides the "Local" kind and the Admin
# Assistant is not offered create_local_mcp_server. Existing local servers stay
# editable, and the API is unchanged. Set False when the desktop app returns.
# Studio reads this through GET /api/admin/system/features.
LOCAL_MCP_SERVERS_PARKED = True

# Native (bearer) session lifetimes.
# Sliding window: each request renews expires_at by this many days.
BEARER_SESSION_SLIDING_DAYS = 30
# Absolute cap: a native session is revoked after this many days regardless of activity.
BEARER_SESSION_ABSOLUTE_DAYS = 90

# One-time native auth code TTL (seconds).  Code is deleted on first use.
NATIVE_AUTH_CODE_TTL_SECONDS = 60

# In-process model-object cache TTL.
# resolve_model() caches the built pydantic-ai Model (including its httpx client)
# for this many seconds so repeated calls within a conversation reuse keep-alive
# connections instead of creating a new TCP+TLS handshake per turn.
# Must align with the clear_model_cache() invalidation list in
# backend/providers/registry.py — any value here ≥ 1 is safe; 300 s is the
# multi-worker staleness window (direct-DB mutations become visible within TTL).
MODEL_CACHE_TTL_SECONDS = 300

# Longest manual conversation title (characters, after trimming).
# Surfaced to clients through ``ConversationPatch.title``'s ``maxLength``.
MAX_CONVERSATION_TITLE_LENGTH = 200

# Longest saved composer draft (characters). A chat message
# has no length limit of its own to mirror (the socket frame is the only bound),
# so the draft gets a generous one of its own: well past any hand-typed prompt,
# well under what the encrypted row should ever hold.
MAX_CONVERSATION_DRAFT_LENGTH = 200_000

# LLM call hygiene constants.
# Temperature for deterministic classification (routing and skill selection).
ROUTING_TEMPERATURE = 0.0
# Temperature / max-tokens for background title generation.
TITLE_TEMPERATURE = 0.3
TITLE_MAX_TOKENS = 64
# Per-turn request-count safety limit passed to UsageLimits.
# Leaves room for up to 3 self-correction retries (retries=2) plus margin.
LLM_REQUEST_LIMIT = 5

# A persona's tool loop streams its FINAL answer
# as `text_chunk` deltas, but cannot know while a model response streams
# whether the response will end in a tool call (a "let me look that up"
# preamble before the call). Each response's text is held back until it is
# this long, or the response ends without a tool call — so a short
# preamble of a tool round is never streamed. Text past this length is
# streamed live; if a tool call still follows, the turn's final `response`
# frame (the whole answer) replaces what the client accumulated.
STREAM_TEXT_HOLDBACK_CHARS = 120

# The longest provider message kept from an error a provider
# reported inside a stream (`backend.agents.llm.ProviderStreamError`) — what
# the logs and the exception text carry. The provider's whole error stays
# reachable as the exception's `__cause__`.
PROVIDER_ERROR_MESSAGE_MAX_CHARS = 300

# The client half: the longest client turn id a
# chat frame may carry for the backend to echo as `turn_id` (the clients
# send a UUID — 36 chars).
CLIENT_TURN_ID_MAX_LEN = 64

# Backend safety-net window for a local relay dispatch round-trip. This must
# generously cover BOTH the user's consent-modal latency (unbounded human time
# on first use of a server this session) AND tool execution, because both happen
# inside this single request/reply. The ACTUAL execution is bounded tightly on
# the client (see LOCAL_TOOL_EXEC_TIMEOUT_MS in apps/desktop localMcp.ts),
# so this only fires if the client is alive but never replies at all.
LOCAL_DISPATCH_TIMEOUT_SECONDS = 300.0

# How many `tools/list` pages `backend.mcp_client.manifest.fetch_manifest` follows
# (MCP `nextCursor` pagination) before giving up. Beyond it the
# fetch fails rather than store a partial tool list — a partial manifest would
# make the next refresh report every tool past the cap as removed.
MANIFEST_MAX_PAGES = 50

# The whole-fetch deadline for `fetch_manifest` across every page;
# each HTTP operation (connect, write, each read) is still bounded by its own
# 10 s timeout. 30 s is three of those: room for a slow but healthy fetch
# (a single page that nearly times out once still finishes), while a slow
# paginating server is cut off at a delay the
# dispatch-time live refresh (inside an employee's turn) and the refresher's
# per-server loop can absorb, instead of MANIFEST_MAX_PAGES x 10 s. On expiry
# the fetch raises ManifestFetchError, so every writer keeps its manifest.
MANIFEST_TOTAL_TIMEOUT_S = 30.0

# --- MCP client transport (backend/mcp_client/transport.py) -----------
# The deadline for one whole `tools/call` operation — initialize, the call,
# every SSE event of its reply. Each HTTP read is still bounded by the
# caller's own per-operation timeout (30 s for a tool call, as);
# this one also stops a server that keeps a reply stream alive with
# keep-alives but never answers. `backend.mcp_client.client.call_tool` retries a
# timed-out call like any transport failure.
MCP_TOOL_CALL_TOTAL_TIMEOUT_S = 60.0
# The most bytes one HTTP response from an MCP server may carry (a JSON
# reply, or the whole SSE stream of one reply). Beyond it the operation fails
# rather than buffer an unbounded answer.
MCP_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
# How much of an HTTP error response's body is read to find its JSON-RPC
# `error.message` (the only part of an error body that may reach a message,
# capped at MCP_ERROR_DETAIL_MAX_CHARS — as).
MCP_ERROR_BODY_PEEK_BYTES = 64 * 1024
MCP_ERROR_DETAIL_MAX_CHARS = 200
# HTTP statuses on a Streamable HTTP `initialize` that mean "this server
# speaks the legacy HTTP+SSE transport" (MCP spec 2025-03-26, backwards
# compatibility): the client then opens the legacy SSE stream at the same URL.
MCP_LEGACY_FALLBACK_STATUSES = frozenset({400, 404, 405})
# The clientInfo CollHive sends in `initialize`.
MCP_CLIENT_NAME = "CollHive"
MCP_CLIENT_VERSION = "1"
# The level the `mcp` SDK's own loggers are held at. Its DEBUG/INFO/ERROR
# lines quote upstream payloads (whole messages, a parse failure's input, the
# session id); CollHive logs its own sanitised line for every failure instead.
MCP_SDK_LOG_LEVEL = "CRITICAL"

# Backend safety-net window for an Admin Control mutating-tool confirm
# round-trip (backend.admin_agent.tools.wrapper.run_admin_tool's
# WS confirm_cb, backend.api.admin.agent_ws.py). Same shape as
# LOCAL_DISPATCH_TIMEOUT_SECONDS above: this covers the admin's unbounded
# human decision time in the confirm panel, not a bounded computation, so it
# is generous. A timeout is treated identically to an explicit decline (the
# tool does not execute) — this constant only bounds how long a turn will
# wait for a human who never answers before giving up.
ADMIN_CONFIRM_TIMEOUT_SECONDS = 300.0

# How long a WebSocket that carries its session token in the first frame
# (`{"type":"auth","token":"..."}`, backend.api.ws_router.read_auth_frame) waits for
# that frame after the upgrade, and the largest such frame it will look at. The frame is read
# BEFORE the client is authenticated, so both bound what an anonymous client can make the server
# hold: a missing, binary, oversized, invalid or late frame closes the socket with 4001
# "Unauthorized", the same as a bad token always has. A session token plus its envelope is
# ~150 bytes; 4096 leaves room for a long IdP JWT.
WS_AUTH_FRAME_TIMEOUT_SECONDS = 5.0
WS_AUTH_FRAME_MAX_BYTES = 4096

# How long GET /api/health waits for the database to answer SELECT 1 before
# reporting the "database" check as down (backend/services/health.py). Was an
# inline default in backend/api/health.py before the probe moved.
HEALTH_DB_PING_TIMEOUT_SECONDS = 2.0

# How long `backend/main.py`'s lifespan shutdown (and `backend/worker.py`'s
# own signal-driven shutdown) waits, in ONE bounded phase, for the
# cancelled background loop task(s) AND every in-flight manual/webhook
# automation run to actually finish unwinding before giving up and moving
# on to the drain regardless (see that note for why this is ONE shared
# phase, not two sequential ones). `.cancel()` only schedules a
# `CancelledError`; a loop's own cancellation handler can itself hang (the
# real shape: `automations/scheduler.py`'s
# `finally: await release_run_lock(...)` on a stuck DB call — 8.1s with no
# ceiling before this constant existed). Anything still pending when this
# times out is logged as one WARNING naming it; shutdown proceeds to the
# drain and engine disposal regardless, since one hung cancellation
# handler must not block everything else from ever being drained.
#
# An in-flight run cancelled WITHIN this window is closed as `error` by
# `graph_runner.run_graph`'s own `except asyncio.CancelledError:` branch
# before this wait returns — it is NOT true that every in-flight run is
# "closed as failed every time" on shutdown: one whose cancellation
# handler does not finish inside this bound is left pending (logged, per
# above) and falls back to `reap_stale_automation_runs` to
# close it later, same backstop as a hard `SIGKILL`/OOM that skips this
# whole graceful path entirely. See ARCHITECTURE.md's "Process roles"
# section and DEPLOYMENT.md's "Worker shutdown" section for the
# operator-facing version of this distinction.
LOOP_SHUTDOWN_TIMEOUT_SECONDS = 3.0

# How long `backend.telemetry.writer.drain_pending_writes` waits for
# outstanding fire-and-forget audit/trace write tasks to finish before giving
# up. Used at process shutdown (backend/main.py's
# lifespan, after the background loops AND in-flight runs above are
# cancelled and awaited in their ONE shared bounded phase — but before the
# engine is disposed) and by the test suite's session-teardown drain
# (backend/tests/integration/conftest.py) — a session or the process must
# never end with a pending audit/trace insert still holding a connection. A
# timeout logs one WARNING naming how many tasks were still pending; it never
# raises, since a slow/stuck audit write must not block shutdown indefinitely.
# Kept BELOW Docker's default `stop_grace_period` (10s,
# see docker-compose.prod.yml — this repo sets no override) so a stuck write
# doesn't consume the whole grace window and get SIGKILLed mid-drain, before
# `dispose_engine()`/uvicorn ever get to finish; see DEPLOYMENT.md's shutdown
# note for the operator-facing version of this constraint.
#
# The loop-wait and the in-flight-run-cancel share the ONE
# `LOOP_SHUTDOWN_TIMEOUT_SECONDS`-bounded phase described above; as two
# sequential phases they would total 3s + 3s + 1s + 5s = 12s, two seconds OVER
# Docker's 10s default `stop_grace_period`. The total
# shutdown time budget is three sequential steps: LOOP_SHUTDOWN_TIMEOUT_SECONDS
# (3s, loops + in-flight runs) + PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS (1s,
# activity stop) + AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS (5s) = 9s worst case.
# The remaining 1s of headroom under Docker's 10s default `stop_grace_period`
# covers `stop_bus()`, `dispose_engine()` and uvicorn's own exit, so the
# total hits the grace period exactly with nothing to spare.
# `test_shutdown_budget_stays_under_docker_grace_period`
# (backend/tests/unit/test_shutdown_budget.py) asserts this arithmetic
# directly so a future change to any of these constants that breaks it fails
# loudly instead of silently reintroducing the SIGKILL risk; if you raise
# any of these constants, that test (and DEPLOYMENT.md's shutdown-grace-period
# note) is what tells you whether headroom still holds.
AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS = 5.0

# Enforced directly here too (not just by the test above) — a bare
# `assert`, so a build that strips asserts (`python -O`) still has the
# test as the real gate, but a normal `import backend.constants` catches
# the mistake immediately during development. +1 second of slack for
# `dispose_engine()`/uvicorn's own exit, matching the arithmetic in the
# comment above.
assert LOOP_SHUTDOWN_TIMEOUT_SECONDS + AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS + 1 <= 10, (
    "the process shutdown budget (LOOP_SHUTDOWN_TIMEOUT_SECONDS + "
    "AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS + 1s headroom) exceeds Docker's 10s default "
    "stop_grace_period -- see the comments on both constants above before raising either."
)

# The process's `process_activity` row is deleted LAST in
# shutdown - after the loops/turns drain (the publisher keeps writing meanwhile)
# and before the engine is disposed. The stop cancels one loop and runs one
# DELETE; this bounds it so a hung database cannot stretch shutdown. 1s keeps
# LOOP (3) + this (1) + AUDIT drain (5) + 1s headroom at Docker's 10s grace.
PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS = 1.0
assert (
    LOOP_SHUTDOWN_TIMEOUT_SECONDS
    + PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS
    + AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS
    + 1
    <= 10
), "the shutdown budget including the activity-row stop exceeds Docker's 10s grace period"

# Attachment limits (applied server-side before persistence).
# Images
# Allowed MIME types for image attachments (mirrors pydantic_ai.messages.ImageMediaType).
ALLOWED_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)
# Maximum plaintext size per image (10 MB).
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# Maximum number of attachments per message (images, documents, sandbox files).
MAX_IMAGES_PER_MESSAGE = 5

# Documents
# Allowed MIME types for document attachments.
# This list mirrors pydantic_ai.messages.DocumentMediaType exactly — keep in sync.
# Source: pydantic_ai.messages.DocumentMediaType (pydantic-ai >=1.106).
ALLOWED_DOCUMENT_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/csv",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # docx
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # xlsx
        "text/html",
        "text/markdown",
        "application/msword",  # doc
        "application/vnd.ms-excel",  # xls
    }
)
# Maximum plaintext size per document (25 MB).
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024

# Maximum number of personas a single conversation may select. Applies only to the first-turn
# `persona_ids` list — see `ChatIncomingMessage.persona_ids`'s docstring.
# Guards against an unbounded list being validated (one `Persona` row fetch
# each) and persisted (one `conversation_personas` insert each) per turn.
MAX_CONVERSATION_PERSONAS = 20

# `persona_required` error details for a turn in an EXISTING conversation
# that has no persona the user can still reach (the copy is split):
# One for a conversation that never had a selection
# (e.g. an automation's delivery thread no connected persona offers), one for
# a conversation whose selected personas all dropped out (disconnected or
# disabled). Refused before anything is persisted. Both point at the
# in-conversation re-pick (`PUT /api/conversations/{id}/personas`); the clients' composer notices
# (packages/chat-core's
# personaSelection.ts) say the same.
PERSONA_REQUIRED_NEVER_SELECTED_DETAIL = (
    "This conversation has no persona to talk to. "
    "Pick a persona to continue, or start a new conversation."
)
PERSONA_REQUIRED_DROPPED_OUT_DETAIL = (
    "None of this conversation's personas is available to you any more. "
    "Pick a persona to continue, or start a new conversation."
)

# `persona_required` detail for a turn in an automation's MONITORING
# conversation — the run record the engine appends every run to. It has no
# persona selection and is read only; unlike the two details above it offers
# no re-pick (decision 2026-09-29).
PERSONA_REQUIRED_MONITORING_DETAIL = (
    "This conversation is an automation's run record and is read only. "
    "Start a new conversation to talk to one of your personas."
)

# 409 detail from `PUT /api/conversations/{id}/personas` on an automation's
# monitoring conversation (`monitoring_conversation`) — checked
# before the selection state.
PERSONA_REPICK_MONITORING_DETAIL = (
    "monitoring_conversation: this is an automation's run record and takes no replies."
)

# A persona selection naming a persona the caller is not connected to, or
# one that is disabled — the first chat
# frame's `invalid_input` and the re-pick endpoint's 422.
PERSONA_SELECTION_UNAVAILABLE_DETAIL = "One of the selected personas is not available to you."

# 409 detail from `PUT /api/conversations/{id}/personas` (`selection_fixed`): a conversation's
# selection is fixed while any
# selected persona is still usable — the re-pick only reopens a
# conversation that has none left (or never had one).
PERSONA_SELECTION_FIXED_DETAIL = (
    "selection_fixed: this conversation still has a persona you can talk to; "
    "its selection cannot be changed."
)

# `fallback_no_attachment_support` error detail: the answering
# model failed, and the backup model that would have taken over cannot read
# the turn's attached file — so it was never sent the file, and the turn
# ends with this instead of a provider error.
FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL = (
    "The AI model is temporarily unavailable, and the fallback model cannot read "
    "the attached file. Please try again in a moment."
)

# `profile_denied` error detail: the user's own
# security profile refused a tool call. Names nothing — neither the skill
# nor the tool — so a refusal can never be used to probe for names.
PROFILE_DENIED_DETAIL = (
    "Your security profile does not allow this action. Ask your administrator if you need it."
)

# `llm_transient` error detail: the model (and every backup) stayed
# unavailable after its retries.
LLM_TRANSIENT_DETAIL = "The AI model is temporarily unavailable. Please try again in a moment."


def llm_transient_detail(requested_wait_ms: int | None, wait_source: str | None = None) -> str:
    """The `llm_transient` error detail — naming the provider's requested
    wait when the model stopped because that wait was over its cap
    (`retry_after_exceeds_cap`). An exhausted quota's reset (*wait_source*
    ``rate_limit_reset``) is worded as such."""
    if requested_wait_ms is None:
        return LLM_TRANSIENT_DETAIL
    total = max(int(round(requested_wait_ms / 1000)), 1)
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((hours, "h"), (minutes, "min"), (seconds, "s")) if n]
    wait = " ".join(parts)
    if wait_source == "rate_limit_reset":
        return (
            f"The AI model's usage quota is used up and resets in {wait} — longer than it is "
            "set to wait. Try again later or ask your administrator to add a backup model."
        )
    return (
        "The AI model is busy and asked to wait "
        f"{wait} — longer than it is set to wait. Please try again later."
    )


# `answer_interrupted` error detail: the answer's stream
# failed after text was shown, it was regenerated once, and the
# regeneration failed too.
ANSWER_INTERRUPTED_DETAIL = (
    "The answer was interrupted and could not be written again. Please try again."
)

# `model_output_limit` error detail: no mention of
# admin settings — the employee can only try again.
MODEL_OUTPUT_LIMIT_DETAIL = "The model ran out of room before it could answer. Try again."

# `model_output_retries` error detail: a model that kept replying
# in a form the call could not use (prose where a tool call was required) until
# pydantic-ai's output-retry ceiling ended the run, on every model of the list.
# Fixed and generic - never the model's own text.
MODEL_OUTPUT_RETRIES_DETAIL = "The model did not give a usable answer. Try again."

# `content_filtered` error detail: the provider's content filter stopped the answer; the same prompt
# would be stopped again, so it is not retryable and not regenerated.
CONTENT_FILTERED_DETAIL = (
    "The AI model's content filter stopped this answer. Try rephrasing your message."
)

# The pre-turn `invalid_input` refusal of a chat frame that still
# carries the retired inline base64 `attachments` field.
INLINE_ATTACHMENTS_RETIRED_DETAIL = "This app sends attachments the old way; please update the app."

# `model_refused` error detail: the model's provider refused the
# request for good (a credit, key, card or access problem, an unknown model)
# and no backup answered. Generic on purpose — the provider's own text can
# carry account links, so it is only ever shown in the Detailed view / debug
# trace (`llm_refused`), the log and the admin socket.
MODEL_REFUSED_DETAIL = (
    "The AI model couldn't answer: its provider refused the request. "
    "If this keeps happening, contact your administrator."
)

# `context_too_long` error detail: the request outgrew the model's
# context window — retrying the same conversation fails again.
CONTEXT_TOO_LONG_DETAIL = (
    "This conversation is too long for the AI model. Start a new conversation, "
    "or ask your administrator for a model with a larger context."
)
AUTOMATION_CONTEXT_TOO_LONG_MESSAGE = (
    "The automation's input is too long for its AI model. Contact your administrator."
)

# The longest provider message kept on a refusal (the trace row,
# the log line) — the same bound as an in-stream provider error's.
MODEL_REFUSAL_MESSAGE_MAX_CHARS = PROVIDER_ERROR_MESSAGE_MAX_CHARS

# How a permanent provider refusal is sorted
# (`backend.providers.refusal.classify_model_refusal`). Matched, lower-cased,
# against the provider's own code (Gemini `error.status`, an OpenAI-compatible
# `error.code` / `error.type`, Anthropic `error.type`) as substrings; the
# first category that matches wins, in the order billing, auth, forbidden,
# not_found, and the HTTP status decides what no code does (402 billing, 401
# auth, 403 forbidden, 404 not_found, else rejected).
# Words are matched as whole tokens (`author_field_missing` is not `auth`),
# so a word lists every form it must catch.
MODEL_REFUSAL_BILLING_CODE_WORDS = (
    "insufficient_quota",
    "customer_verification_required",
    "billing",
    "payment",
)
# A `RESOURCE_EXHAUSTED` code is a billing problem only with one of these in
# the provider's message (or a 402 status); on its own it is a rate limit.
MODEL_REFUSAL_RESOURCE_EXHAUSTED_CODE = "resource_exhausted"
MODEL_REFUSAL_BILLING_MESSAGE_WORDS = ("credit", "billing", "prepayment", "payment")
# `auth` is the kind of an in-stream error.
MODEL_REFUSAL_AUTH_CODE_WORDS = (
    "invalid_api_key",
    "auth",
    "authentication",
    "authentication_error",
    "unauthenticated",
    "unauthorized",
)
MODEL_REFUSAL_AUTH_MESSAGE_WORDS = ("api key not valid",)
MODEL_REFUSAL_FORBIDDEN_CODE_WORDS = (
    "permission",
    "permission_denied",
    "permission_error",
    "forbidden",
)
MODEL_REFUSAL_NOT_FOUND_CODE_WORDS = ("not_found",)
# The request outgrew the model's context window: OpenAI's
# `context_length_exceeded`, Anthropic's `invalid_request_error` with a
# "prompt is too long" message, Gemini's `INVALID_ARGUMENT` with an "input
# token count … exceeds the maximum" message, any 413. Checked first.
MODEL_REFUSAL_TOO_LONG_CODE_WORDS = ("context_length_exceeded", "context_length")
MODEL_REFUSAL_TOO_LONG_MESSAGE_WORDS = (
    "prompt is too long",
    "maximum context length",
    "exceeds the context window",
    "exceeds the context length",
    "exceeds the maximum number of tokens",
    "too many tokens",
    "input is too long",
)
# Every URL in a refusal's message is replaced by this in the `llm_refused`
# trace row (employees with Detailed view read it; the provider's text can
# carry account links). The log line and the admin socket keep the full text.
MODEL_REFUSAL_LINK_PLACEHOLDER = "[link]"
# The category in plain words — the log line and the Admin Assistant's error
# (the clients' copy is `describeRefusalCategory` in chat-core).
MODEL_REFUSAL_CATEGORY_WORDS = {
    "billing": "billing or credits problem at the provider",
    "auth": "the provider rejected the API key",
    "forbidden": "the provider denied access",
    "not_found": "the provider doesn't know this model",
    "rejected": "the provider rejected the request",
    "too_long": "the conversation is longer than the model's context window",
}

# The Admin Assistant socket's error detail for the same refusal
# (admin-only, so it names the provider's own text), and the sanitized
# `last_error` of an automation run — which names no provider text (the owner
# reads it in a run thread).
ADMIN_MODEL_REFUSED_DETAIL = "The AI model refused the request: {summary}"
AUTOMATION_MODEL_REFUSED_MESSAGE = (
    "The automation's AI model couldn't answer: its provider refused the request. "
    "Contact your administrator."
)

# `skill_not_invocable` error detail: the
# turn invoked a skill (the `/` picker) that no persona the conversation
# still selects offers, or that was disabled.
SKILL_NOT_INVOCABLE_DETAIL = (
    "That skill is not available in this conversation any more. "
    "Pick another one, or send your message without a skill."
)

# Whether an `error` frame's code is retryable — the ONE place
# this is decided, for the live frame (`backend/api/chat.py::_error_frame`)
# and for a reloaded prompt (`retry_eligibility`, from the attempt's
# recorded `turn_error` code). Every code `backend/api/chat.py` sends is
# listed (a unit test holds this); an unlisted code is not retryable.
ERROR_CODE_RETRYABLE: dict[str, bool] = {
    # Retryable: the same prompt can succeed on a second attempt.
    "llm_transient": True,  # the model stayed unavailable after its retry and backup
    "routing_error": True,  # the Supervisor's routing call failed
    "fallback_no_attachment_support": True,  # the model failed; its backup can't read the file
    "oauth_transient_error": True,  # the identity provider was briefly unreachable
    "internal_error": True,  # unexpected (incl. a mid-answer failure not seen as the model's)
    # The model's provider refused the request for good — the
    # account is the remedy, but ↻ Retry stays: it works once an admin fixed
    # it, or on a persona whose model has a working backup.
    "model_refused": True,
    # The answer dropped mid-stream, and its one regeneration
    # failed too.
    "answer_interrupted": True,
    # The user pressed Stop between or during tool calls (or while
    # the prompt waited for a slot). Nothing failed - Retry re-runs the prompt,
    # and Continue is offered when tool calls were checkpointed.
    "stopped": True,
    # A paused turn's resume could not be started or read
    # back (its stored state is unreadable) - Retry runs the prompt again.
    "paused_resume_failed": True,
    # The model hit its output limit before answering, on every
    # model of the list (after one retry each).
    "model_output_limit": True,
    # The model kept answering in a form the call could not use
    # (pydantic-ai's output retries exhausted), on every model of the list.
    "model_output_retries": True,
    # Not retryable: input, validation, access or configuration.
    # A Continue naming no message that may be continued — not
    # the conversation's latest message, or not cut off any more.
    "continue_not_allowed": False,
    # A `resume_of` naming no prompt whose failed attempt may be
    # continued (no stored tool calls, not the latest prompt, not retryable).
    "resume_not_allowed": False,
    "empty_message": False,
    "invalid_input": False,
    "invalid_attachment": False,
    "model_no_image_support": False,
    "model_no_document_support": False,
    "not_found": False,
    "persona_required": False,
    "profile_denied": False,
    "rbac_denied": False,
    "undeclared_tool": False,
    "skill_not_invocable": False,
    "no_skills": False,
    "oauth_consent_error": False,
    "oauth_server_not_found": False,  # the consent's server no longer exists
    "tool_error": False,  # the integration failed or refused the credential
    "retry_not_allowed": False,
    # The provider's content filter stopped the answer — the
    # same prompt would be stopped again.
    "content_filtered": False,
    # The conversation outgrew the model's context window.
    "context_too_long": False,
    "session_expired": False,
    # Automation-run failures a second try cannot fix (chat never
    # sends these; `backend.automations.run_failure.run_error_code` does).
    "policy_blocked": False,  # the chat policy refused the step's prompt
    "clarification_needed": False,  # an unattended step asked a question
    "skill_unavailable": False,  # the step's skill or persona is disabled
    "credential_required": False,  # a per-user credential is missing
    # A service's target system refused the owner's credential
    # (stored, so the owner replaces it, then resumes).
    "credential_refused": False,
    "automation_config_error": False,  # the graph is malformed or misconfigured
    "autonomy_denied": False,  # the autonomy ceiling refused a write
    "rerun_graph_edited": False,  # a Continue refused: the graph changed since
    "rerun_persona_changed": False,  # a Continue refused: another persona now runs the step
    # A second prompt for a conversation whose turn is still
    # queued or running (one turn at a time per conversation), and a prompt
    # sent while the process drains for shutdown. Nothing was stored.
    "turn_in_progress": False,
    "server_restarting": False,
}


def error_retryable(code: str) -> bool:
    """Whether an `error` frame with *code* is retryable."""
    return ERROR_CODE_RETRYABLE.get(code, False)


# The sequence a turn's `turn_error` trace row is written with —
# after every other event of the turn (its own counters are inside the
# failed run and not reachable from `chat.py`; a turn writes far fewer).
TURN_ERROR_TRACE_SEQUENCE = 1_000_000
# The `turn_stopped` row of a turn the user stopped - just before
# its `turn_error` (a stop between tool calls also writes one).
TURN_STOPPED_TRACE_SEQUENCE = 999_999
# The `turn_paused` row of a turn that paused.
TURN_PAUSED_TRACE_SEQUENCE = 999_998
# The `tool_confirm` row (outcome `stopped`) of a card ended by Stop.
TOOL_CONFIRM_STOPPED_TRACE_SEQUENCE = 999_997

# The sequence the first turn's title generation writes its
# `llm_step_models` row with — it runs in the background after the turn's
# own events (whose counters it cannot reach), and before any `turn_error`
# (a title is generated only for a turn that answered).
TITLE_TRACE_SEQUENCE = 900_000

# A running chat turn's heartbeat. While a turn runs, a
# background task (`backend.services.turn_heartbeat`) stamps its prompt's
# `messages.heartbeat_at` at once and then every
# CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS, from its own short session, through
# model retry waits and the soft-limit pause
# alike. A prompt with no recorded outcome (no reply, no audit row) whose
# heartbeat is younger than CHAT_TURN_HEARTBEAT_STALE_SECONDS is still
# running somewhere: its ↻ Retry is refused, so one prompt is never run
# twice at once. Older than that, the process running it is gone (a crash
# mid-turn) and ↻ Retry is allowed. The staleness is a small multiple of the
# interval, so a beat or two lost to a slow database never reads as a crash.
CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS = 30
CHAT_TURN_HEARTBEAT_STALE_SECONDS = 120
# How long a turn's end waits for its cancelled heartbeat task to finish
# (one in-flight UPDATE); past it the turn ends anyway, never delayed by it.
CHAT_TURN_HEARTBEAT_STOP_TIMEOUT_SECONDS = 5.0

# The age rule for a prompt with NO
# heartbeat (`messages.heartbeat_at` NULL) — one stored before the heartbeat
# shipped (migration 0133). Such a prompt with no recorded outcome is treated
# as possibly still running on another connection until it is this old, as
# before. A prompt stored since always carries a heartbeat once its turn
# starts, and the heartbeat rule above decides it instead.
CHAT_TURN_MAX_RUNNING_SECONDS = 1800

# A `retry_of` frame that names no message the turn may re-run —
# not this user's latest user message in the conversation (or it is gone, or
# one of its attachments can no longer be read). Nothing is stored.
RETRY_NOT_ALLOWED_DETAIL = (
    "That message can't be sent again. Only your latest message in this "
    "conversation can be retried."
)

# A `continue_of` frame that names no message that may be continued
# — not the conversation's latest message, not an answer, or not cut off any
# more (another tab already continued it). Nothing is stored or called.
CONTINUE_NOT_ALLOWED_DETAIL = (
    "That answer can't be continued. Only the latest answer, while it is cut off, can be."
)

# A `resume_of` frame that names no prompt whose failed attempt may
# be continued — not the conversation's latest unanswered prompt, no tool calls
# stored for it (a Retry is the way out), or one of its files can no longer be
# read. Nothing is stored or called.
RESUME_NOT_ALLOWED_DETAIL = (
    "That turn can't be continued. Only your latest message, while its failed "
    "attempt kept its tool calls, can be — use Retry to start it again."
)

# The `resume_state` column's format version, and the most
# characters of its JSON a failed turn stores (a larger set is not stored: the
# turn then offers Retry only). Every stored result is already capped, so this bounds the number of
# calls times that cap.
RESUME_STATE_VERSION = 1
RESUME_STATE_MAX_CHARS = 2_000_000

# The user turn that follows the replayed tool calls and results
# when a failed turn is continued (`resume_of`). The model gets the request,
# then each call the failed attempt made with the result it was sent (none is
# run again), then this. Tool use stays open to it.
RESUME_TURN_INSTRUCTION = (
    "Your previous attempt at the request above stopped because of an error, "
    "after the tool calls and results shown. Those calls already ran and their "
    "results are above: do not call them again. Carry on from where you stopped. "
    "Call further tools only if the request still needs them, otherwise give the "
    "user your answer. A result that ends in a cut marker was shortened, and the "
    "rest of it is no longer available."
)

# The carry-on turn of a run resumed after an `ask_user` question
# (not an error: nothing failed). Answered: the answer is the call's result
# above. Skipped or expired: the call's result is `{declined: true}`.
RESUME_USER_CHOICE_ANSWERED_INSTRUCTION = (
    "The user answered your ask_user question; the answer is the tool result above. "
    "Continue the request."
)
RESUME_USER_CHOICE_DECLINED_INSTRUCTION = (
    "The user did not choose (they skipped the question or did not answer it); "
    "continue as best you can, or say what you need."
)

# Text marker appended to the routing/skill-selection message when the user has
# attached one or more images to their turn.  Routing and skill-selection are
# deliberately text-only (no image bytes), but the router must know an image is
# present so it does NOT request one from the user again.
# Format: one positional {} for the image count (int).
IMAGE_ATTACHMENT_ROUTING_MARKER = "[The user attached {} image(s).]"

# Generic attachment marker — used when the turn contains documents (or a mix).
# Format: one positional {} for the total file count (int).
ATTACHMENT_ROUTING_MARKER = "[The user attached {} file(s).]"

# ---------------------------------------------------------------------------
# Attachment -> tool argument binding
# ---------------------------------------------------------------------------
# The model NAMES an attachment; the backend SUBSTITUTES the bytes immediately
# before MCP dispatch (see ARCHITECTURE.md "Attachment -> tool argument
# binding"). These constants build the informative marker appended after
# ATTACHMENT_ROUTING_MARKER / IMAGE_ATTACHMENT_ROUTING_MARKER above, and the
# token format substitution in backend/agents/groups/base.py matches against.

# Reference-token format. Format: one positional {} for the zero-based
# attachment index. `_execute_skill_call` substitutes an argument whose value
# is EXACTLY this token (whole-string match) with the attachment's base64
# plaintext, immediately before dispatch.
ATTACHMENT_TOKEN_FORMAT = "<attachment:{}>"

# One line of per-attachment detail appended to the marker so the model can
# name a REAL filename/media type instead of inventing one (an observed
# failure: the model invented report.pdf/csv/xlsx, each ENOENT).
# Format: three positional {} — token, filename, media_type (in that order).
ATTACHMENT_DETAIL_LINE = '  - {}: "{}" ({})'

# Fallback label when an attachment has no filename (e.g. a pasted image).
ATTACHMENT_UNNAMED_FILENAME = "unnamed file"

# Appended after the per-file detail lines. States the token convention and
# explicitly forbids inventing a file path — the exact instruction an earlier
# bug report showed was missing.
ATTACHMENT_TOKEN_INSTRUCTIONS = (
    "To pass an attached file's content to a tool argument, use the EXACT "
    'token string shown above (e.g. "<attachment:0>") as the argument\'s '
    "value — the real file content is substituted automatically immediately "
    "before the tool is called. NEVER invent a file path or filename as a "
    "literal argument value; only use one of the tokens listed above."
)

# A sandbox-only file (a media type no model reads) is named to
# the model by token, name, type and size, never by content. Format: four
# positional {} — token, filename, media_type, human-readable size.
ATTACHMENT_SANDBOX_LINE = '  - {}: "{}" ({}, {}) [sandbox-only]'
# A line for an attachment of an EARLIER message, offered to import_attachment.
ATTACHMENT_EARLIER_HEADER = "Earlier attachments in this conversation (not copied yet):"
ATTACHMENT_EARLIER_LINE = '  - {}: "{}" ({}, {})'
# Appended when the message carries a sandbox-only file or earlier attachments
# are offered. Never claims the model can read a sandbox-only file.
ATTACHMENT_SANDBOX_INSTRUCTIONS = (
    "A file marked [sandbox-only]: its bytes are not attached to this message; use the "
    "environment's tools (read_file, exec) to read or process it. Files attached to "
    "this message are copied into the environment's /work/in on your first call to it. "
    "To use a file from an earlier message, call the environment's import_attachment tool "
    "with its exact <attachment:N> token."
)

# Chat policy enforcement constants.
# Default refusal message when a guard model blocks a turn and no custom
# refusal_message is configured on the role or global policy.
CHAT_POLICY_DEFAULT_REFUSAL = (
    "I'm sorry, but I'm not able to help with that request. "
    "Please contact your administrator if you believe this is an error."
)

# ---------------------------------------------------------------------------
# Skill mutating-flag inference
# ---------------------------------------------------------------------------

# HTTP methods that are read-only (idempotent, no side effects).
# A skill bound to a wrapper HTTP operation using one of these methods is
# inferred as non-mutating (mutating=False).
READ_ONLY_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})

# HTTP methods that modify server state.
# A skill bound to a wrapper HTTP operation using one of these methods is
# inferred as mutating (mutating=True).
MUTATING_HTTP_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# ---------------------------------------------------------------------------
# Audit Stats Explorer
# ---------------------------------------------------------------------------

# Maximum time-range span allowed in a stats query (days).
# Wider ranges would perform full scans; the timestamp index makes 90 days fast.
STATS_MAX_TIME_RANGE_DAYS = 90

# Hard cap on the number of rows returned by a stats query.
# Prevents accidental large result sets in high-cardinality GROUP BY queries.
STATS_MAX_ROWS = 10_000

# Employee Tool Calls search (decisions 2026-10-28). A search with no
# range covers the last AUDIT_SEARCH_DEFAULT_DAYS days; a range wider than
# AUDIT_SEARCH_MAX_RANGE_DAYS is refused (422) so one request can never become a
# long scan. Older data stays reachable by moving the window. The page size is
# capped at AUDIT_SEARCH_MAX_LIMIT (default AUDIT_SEARCH_DEFAULT_LIMIT).
AUDIT_SEARCH_DEFAULT_DAYS = 30
AUDIT_SEARCH_MAX_RANGE_DAYS = 90
AUDIT_SEARCH_DEFAULT_LIMIT = 100
AUDIT_SEARCH_MAX_LIMIT = 200
# `q` is a trigram-indexed substring match (migration 0164): under 3 characters
# it has no trigram to use and scans the whole window (seconds at 1M rows), so
# it is refused (422). The upper bound keeps a URL-borne term sane.
AUDIT_SEARCH_MIN_Q_LENGTH = 3
AUDIT_SEARCH_MAX_Q_LENGTH = 200
# Safety net: the search runs under this statement_timeout; past it the request
# is a 422 asking to narrow the dates or the search.
AUDIT_SEARCH_TIMEOUT_MS = 5000

# ---------------------------------------------------------------------------
# Automations scheduler/runner
# ---------------------------------------------------------------------------

# Env var key for the scheduler polling interval.
ENV_AUTOMATION_SCHEDULER_INTERVAL = "AUTOMATION_SCHEDULER_INTERVAL_SECONDS"

# How often the scheduler wakes to claim and execute due automations (seconds).
# Lower values reduce delivery latency; higher values reduce DB polling load.
DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS = 60

# Advisory-only token budget for a single ai_step call within an automation
# run. `runner.py::_execute_ai_step` compares a call's actual usage against
# this and logs a WARNING when it's exceeded — nothing terminates the run
# or blocks further steps/iterations. Not a hard cap: a `for_each` loop can
# still run this many tokens per iteration, indefinitely. The
# LLM_REQUEST_LIMIT constant caps the number of LLM round-trips per call,
# not per run either.
AUTOMATION_MAX_TOKENS = 20_000

# Maximum number of due automations claimed per scheduler tick.
# Limits the blast radius of a backlog; the next tick picks up the remainder.
AUTOMATION_SCHEDULER_BATCH = 10

# Minimum interval between successive runs of the same automation (seconds).
# Block-level caps.poll_interval_seconds can raise this floor; they cannot
# lower it below this value.  Prevents "every second" misconfigurations.
AUTOMATION_MIN_POLL_INTERVAL_SECONDS = 60

# How long an `automation_runs` row may sit at status='running' before the
# reaper (backend/services/automation_runs_reaper.py) treats it as
# abandoned by a worker that died mid-run (SIGKILL, OOM, a deploy) and
# closes it as `error`. `graph_runner.run_graph` always closes
# its own row in a `finally`-equivalent set of return points — this is the
# backstop for the one case that skips them: the process itself ending
# before any of them run.
#
# Six hours is a heuristic, not a derived bound — there is no actual
# wall-clock cap on a run's duration to size it against.
# AUTOMATION_MAX_TOKENS is advisory-only (a per-call WARNING, nothing
# enforced) and LLM_REQUEST_LIMIT bounds round-trips per agent call, not
# per run, so a `for_each` over a large list can legitimately run far
# longer than six hours and get transiently mismarked `error` by this
# reaper while it's still healthy and running. `close_automation_run`'s
# upsert is unconditional, so the run's own real completion —
# whenever it finishes — overwrites the reaper's row with the correct
# terminal status; the mismark is a display glitch for however long the
# run outlives this threshold, not a lost or corrupted result.
AUTOMATION_RUN_STALE_AFTER_SECONDS = 6 * 60 * 60

# Cap on how many automation display names a single automation-block's
# `BlockResponse.used_in_names` carries (the
# list was unbounded and now also reaches the admin assistant's prompt via
# the `list_automation_blocks` tool). `used_in` stays the TRUE total usage
# count regardless of this cap — only the name list is truncated, ordered by
# automation display name (backend.services.automation_blocks._usage_by_block).
AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT = 20

# GET /api/automations/deliveries: default and
# maximum page size for the chat's delivery list (the thread strip's data) — newest
# chat-bound run deliveries first. Mirrors the shape of every other listing
# cap in this file (a sane default, an admin/UI-unreachable ceiling).
AUTOMATION_DELIVERIES_DEFAULT_LIMIT = 20
AUTOMATION_DELIVERIES_MAX_LIMIT = 100

# GET /api/automations/{id}/runs — the run-history read
# backing the automation instance view's "Recent runs"
# table. Mirrors the Deliveries pair above (a sane default, an
# admin/UI-unreachable ceiling) — one caller's own instance's run history is
# bounded the same way regardless of how many runs it has ever produced.
AUTOMATION_RUN_HISTORY_DEFAULT_LIMIT = 20
AUTOMATION_RUN_HISTORY_MAX_LIMIT = 100

# The employee chat's Dashboard (`GET /api/dashboard`): every conversation with a
# dot (working, waiting, failed, results ready) up to this many - the Needs you /
# Running / Results ready counts and the sidebar badge are true totals within it...
DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT = 200
# ...of the candidates the cheap indexed predicates name (a turn queued, running or
# paused, or a newest message the owner has not seen), newest first, at most this many
# are classified; past it the dashboard says its counts are cut.
DASHBOARD_CANDIDATES_LIMIT = 1000
# ...plus the newest conversations for "Recently"...
DASHBOARD_RECENT_CONVERSATIONS_LIMIT = 5
# ...the automation runs in flight and the newest finished ones...
DASHBOARD_RUNNING_RUNS_LIMIT = 50
DASHBOARD_RECENT_RUNS_LIMIT = 5
# ...and how many paused turns carry their stored reason and tool card.
DASHBOARD_PAUSES_LIMIT = 20

# What a failed automation run's Retry and Continue need (the
# webhook request that started it, the outputs of its finished steps, the
# failed AI step's tool calls, the writes it made) is kept encrypted with the
# owner's key for this many days, then purged by the housekeeping reaper; the
# buttons go away with it.
AUTOMATION_RUN_STATE_RETENTION_DAYS = 7
# Most characters of one stored blob (the finished steps' outputs, the failed
# step's resume record). A larger blob is not stored: the run then offers
# Retry only (outputs) or no Continue (the failed step's calls).
AUTOMATION_RUN_STATE_MAX_CHARS = 2_000_000
# The stored record's format version.
AUTOMATION_RUN_STATE_VERSION = 1

# A personal skill's name + description are screened by the
# caller's chat policy when saved, FAIL-CLOSED — when the guard cannot run
# the save is refused with this (HTTP 503), distinct from the policy's own
# refusal message (HTTP 422).
PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL = (
    "This skill could not be checked against your workspace's chat policy right now, "
    "so it was not saved. Please try again."
)

# GET /api/personas/{id}/history: `limit` is the rows listed PER AUTOMATION on the persona card - at
# most
# this many distinct delivery threads (or runs that left none), newest first - so
# a busy automation cannot hide the others' threads. The card shows 3, so 3 is the
# default; 50 stays the ceiling. There is no overall limit: the response is bounded
# by the automations a persona has times `limit`.
EMPLOYEE_PERSONA_HISTORY_DEFAULT_LIMIT = 3
EMPLOYEE_PERSONA_HISTORY_MAX_LIMIT = 50
# The runs read from the database per automation before they are reduced to
# distinct threads: headroom so a thread delivered to by several runs (a "single"
# delivery mode) still leaves `limit` distinct rows when the runs are one per day.
EMPLOYEE_PERSONA_HISTORY_PER_AUTOMATION = 25

# The sidebar's persona-partitioned conversation groups. A group
# lists this many conversations collapsed (the former "Recent conversations"
# count), and "Show all" loads CONVERSATION_GROUP_PAGE_SIZE more per page.
CONVERSATION_GROUP_DEFAULT_LIMIT = 10
CONVERSATION_GROUP_PAGE_SIZE = 50
CONVERSATION_GROUP_MAX_LIMIT = 100

# The composer's prompt history (`GET /api/conversations/prompt-history`).
# Prompts are encrypted per user, so a search decrypts them in the service: it reads at
# most PROMPT_HISTORY_SCAN_LIMIT of the caller's newest prompts in the selected persona(s)
# (the older ones are not searched), and returns at most `limit` distinct ones, the default
# when the client sends none, never more than PROMPT_HISTORY_MAX_LIMIT.
PROMPT_HISTORY_SCAN_LIMIT = 500
PROMPT_HISTORY_DEFAULT_LIMIT = 20
PROMPT_HISTORY_MAX_LIMIT = 50
PROMPT_HISTORY_MAX_QUERY_LENGTH = 200
PROMPT_HISTORY_MAX_PERSONAS = 20

# Sanitized generic error persisted to `automations.last_error` when a run fails via the runner's
# generic `except Exception` /
# `LLMTransientError` branches — which have no pre-composed friendly string to
# reuse. The real exception is logged (ERROR, exc_info=True) but NEVER put
# here: it can carry internal paths, a stack detail, or a secret embedded in
# a provider error message (two-tier error discipline).
AUTOMATION_GENERIC_ERROR_MESSAGE = (
    "The automation hit an unexpected error and stopped — contact your administrator."
)

# Fixed message closing an in-flight `automation_runs` row as `error` when
# the process running it is shutting down — a worker's SIGTERM/SIGINT handler cancels its
# in-flight scheduled/manual runs deliberately, rather than leaving the row
# `running` forever for the abandoned-run reaper (`reap_stale_automation_runs`)
# to eventually notice, which stays the backstop for a HARD kill (SIGKILL,
# OOM) this graceful path never gets a chance to run for. Distinct from
# `AUTOMATION_GENERIC_ERROR_MESSAGE` so a reader of `automations.last_error`/
# a per-run delivery thread can tell "the process was shut down mid-run"
# (retry on the next tick/click is expected to just work) apart from "the
# run itself failed" (worth investigating before retrying).
AUTOMATION_CANCELLED_ERROR_MESSAGE = (
    "This automation run was interrupted by a server shutdown or restart and did "
    "not finish — it will run again on its next scheduled tick, or you can "
    'click "Run now".'
)

# Prefix prepended to a `library_skill` ai_step's delivered result — the
# monitoring-thread message, and (via the same string flowing through
# `namespace[output_key]`) any downstream `delivery` step's content — plus
# the audit row's `response_summary`, whenever `SupervisorResult.tool_less`
# is True: the pinned skill's tool loop made zero successful tool calls
# this turn, so the text is the model's own words, not retrieved data
# (the maintainer's decision "deliver, but mark it"). The
# run still classifies SUCCESS — this is a visibility marker, not a
# failure; see `backend/automations/runner.py::_execute_ai_step`.
AI_STEP_TOOL_LESS_PREFIX = (
    "⚠ This step's answer is not grounded in a tool result (no tool call "
    "succeeded) — the content below is the model's own, not retrieved data."
)

# An ai_step whose answer was cut off by the model's
# output limit keeps its partial output (it flows on to later steps and
# deliveries as today — a webhook body is never touched); the CHAT threads say
# so. `AI_STEP_CUT_OFF_NOTE` closes the monitoring-thread message of the cut-off
# step itself, `RUN_CUT_OFF_DELIVERY_NOTE` a chat delivery step's message once
# any step of the run was cut off (a delivery step cannot tell which upstream
# step fed it). The run's `automation_runs.cut_off_steps` counts the steps.
AI_STEP_CUT_OFF_NOTE = (
    "⚠ This answer was cut off — the model reached its length limit, so it may be incomplete."
)
RUN_CUT_OFF_DELIVERY_NOTE = (
    "⚠ A step of this run was cut off — the model reached its length limit — "
    "so the content above may be incomplete."
)

# ---------------------------------------------------------------------------
# for_each loop execution
# ---------------------------------------------------------------------------

# Defensive fallbacks used ONLY when a for_each step's own admin block config
# is missing/malformed: the seeded block always sets
# config.default_item_cap=10 / caps.hard_ceiling=100, but a for_each's cap
# resolution must never crash on a bad admin row — fall back to something
# sane instead. Mirrors the seed's own values (backend/db/seed.py) so the
# fallback is behaviourally identical to a freshly-seeded block.
DEFAULT_AUTOMATION_LOOP_ITEM_CAP = 10
DEFAULT_AUTOMATION_LOOP_HARD_CEILING = 100

# Generic, USER-SAFE marker for a for_each iteration that failed (the
# iteration's own error entry in the loop's result list). The
# list is DELIVERED content (it reaches the owner's chat via a downstream
# delivery step), so it must never carry an internal exception CLASS NAME
# (e.g. "AutonomyCeilingError"), which would reach the owner verbatim
# this way. The real class name still goes to the
# log (sanitized-error discipline); this marker is what the owner sees.
AUTOMATION_LOOP_ITEM_ERROR_MARKER = "item_failed"

# ---------------------------------------------------------------------------
# Automation webhooks (runtime slice — TOKEN auth only)
# ---------------------------------------------------------------------------

# HTTP header a caller must present the webhook's per-automation secret in.
WEBHOOK_SECRET_HEADER = "X-Webhook-Secret"

# Number of random bytes fed to secrets.token_urlsafe() to mint the opaque
# webhook_id URL locator. Must be non-enumerable (NOT the automation UUID) —
# see AutomationTriggerWebhook. token_urlsafe(n) yields ~1.3*n URL-safe characters.
WEBHOOK_ID_BYTES = 24

# Number of random bytes fed to secrets.token_urlsafe() to mint the
# per-webhook secret. Shown to the caller exactly once (compose response);
# only its sha256 hash is ever stored (AutomationTriggerWebhook.secret_hash).
WEBHOOK_SECRET_BYTES = 32

# Hard cap on an inbound webhook request body (bytes). Larger requests are
# rejected with 413 before being parsed or passed to the ai_step.
WEBHOOK_MAX_PAYLOAD_BYTES = 65_536

# Per-webhook rate limit (requests allowed per rolling 60s window). A simple
# in-memory per-process fixed-window counter — multi-worker exactness is a
# known limitation, same precedent as backend/api/relay_registry.py's
# in-memory relay registry (a shared Redis bus is deferred, see that module's
# docstring).
WEBHOOK_RATE_LIMIT_PER_MINUTE = 60

# ---------------------------------------------------------------------------
# Outbound automation delivery webhooks (CollHive POSTs the
# ai_step result to a user-supplied URL, signed).
# ---------------------------------------------------------------------------

# Timeout (seconds) for the outbound signed POST to a `delivery/webhook`
# automation's configured target URL. A slow/unresponsive receiver must not
# hang the run — backend.automations.delivery_webhook.send_delivery_webhook
# treats a timeout as a delivery failure (logged, non-fatal; see
# backend/automations/runner.py's _deliver_webhook docstring).
DELIVERY_WEBHOOK_TIMEOUT_SECONDS = 15.0

# ---------------------------------------------------------------------------
# Automation composer graph save
# ---------------------------------------------------------------------------

# Path colors auto-assigned, in this order, when a whole-graph save (``PUT
# /api/automations/{id}/graph``) adds a condition outcome path with no
# explicit ``color`` (locked decision) — deterministic by the path's
# position within its condition's own path list in the payload. Sourced from
# the design handoff's ONLY two documented path colors
# (the handoff's "Design Tokens" table — the bundle was removed 2026-09-08) — the
# "overdue"/accent tone and the "all clear"/path-blue tone —
# ``packages/chat-ui/src/automationBoardLogic.ts``'s ``KNOWN_PATH_TONES``
# resolves these exact two hexes to their themed border/swatch/text tokens,
# so a save-time auto-assignment from this list renders themed, not as an
# arbitrary raw-hex swatch). Two entries are sufficient for the schema as it
# stands: a condition has AT MOST 2 paths (``UNIQUE(condition_step_id,
# when)``, migration 0080 — the locked `when` model is exactly if/else, see
# the composer's locked decision), so a save never needs a 3rd color here. If a
# future schema change ever allows more than 2 paths on one condition, this
# list must grow first (auto-assignment would otherwise silently repeat a
# color) — a deliberate, documented limitation rather than an oversight.
AUTOMATION_PATH_COLOR_PALETTE: list[str] = ["#d9b878", "#5f8fa8"]

# ---------------------------------------------------------------------------
# Local accounts (schema + local login + bootstrap admin)
# ---------------------------------------------------------------------------

# First-boot seed only, like PUBLIC_URL/OIDC_ISSUER — if set and no active
# local admin exists yet, backend.db.seed.seed_bootstrap_admin creates one
# and logs a one-time setup link. No default: unset means "don't bootstrap".
ENV_BOOTSTRAP_ADMIN_EMAIL = "BOOTSTRAP_ADMIN_EMAIL"

# Minimum length for a local-account password (setup and change-password).
# Argon2id itself has no length ceiling worth enforcing here; this is a
# floor only.
MIN_LOCAL_PASSWORD_LENGTH = 12

# One-time setup-link TTL. The token is stored hashed (sha256) in
# user_setup_tokens.token_hash; the raw token is shown to the operator (log
# line / CLI stdout) exactly once and never persisted.
ENV_SETUP_TOKEN_TTL_HOURS = "SETUP_TOKEN_TTL_HOURS"
DEFAULT_SETUP_TOKEN_TTL_HOURS = 24
# Random bytes fed to secrets.token_urlsafe() to mint a setup token.
SETUP_TOKEN_BYTES = 32

# MCP OAuth consent claim. The callback stores the exchanged
# token UNCLAIMED on the pending row and hands the completing window a
# one-time claim handle (stored only as its sha256); the app that started the
# consent claims it with an authenticated call, and the token is stored only
# for the user who started it. The handle travels in the URL fragment (desktop
# window, mobile return URL) under OAUTH_CLAIM_PARAM, or in the
# OAUTH_CALLBACK_MESSAGE_TYPE postMessage to the opener (web, admin) — the
# same names packages/api-client/src/oauth-consent.ts reads.
OAUTH_CLAIM_HANDLE_BYTES = 32
OAUTH_CLAIM_PARAM = "collhive_claim"
OAUTH_CALLBACK_MESSAGE_TYPE = "collhive-oauth-callback"
# The refusal code every failed claim answers with — unknown, used, expired
# and someone else's handle alike, so a refusal is no existence oracle.
OAUTH_CLAIM_REFUSED_CODE = "consent_claim_invalid"
# The admin portal's bare hostname (docker-compose.prod.yml passes it to the
# backend). With public_url's scheme it is one of the origins the consent
# page may post its claim handle to. Empty means unset.
ENV_ADMIN_DOMAIN = "ADMIN_DOMAIN"
DEFAULT_ADMIN_DOMAIN: str | None = None

# How long an employee's per-user tool view
# (``user_mcp_tool_views``, one ``tools/list`` made with their own static
# credential) is trusted before a dispatch re-fetches it. One day, the same
# interval the background manifest refresher uses for the shared catalogue.
# Resolved and validated ONCE, here at import (the RUN_CONCURRENCY_LIMIT
# posture): it is read on every dispatch, where a bad value
# would otherwise raise mid-turn (non-integer), overflow ``timedelta``
# (huge) or re-fetch on every turn (0 or negative). Must be 1..one year.
ENV_USER_TOOL_VIEW_TTL_SECONDS = "USER_TOOL_VIEW_TTL_SECONDS"
DEFAULT_USER_TOOL_VIEW_TTL_SECONDS = 86_400
MAX_USER_TOOL_VIEW_TTL_SECONDS = 365 * 86_400


def _parse_user_tool_view_ttl_seconds() -> int:
    raw = env_str(ENV_USER_TOOL_VIEW_TTL_SECONDS, None)
    if raw is None:
        return DEFAULT_USER_TOOL_VIEW_TTL_SECONDS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{ENV_USER_TOOL_VIEW_TTL_SECONDS}={raw!r} is not a valid integer — set it "
            f"to a whole number of seconds from 1 to {MAX_USER_TOOL_VIEW_TTL_SECONDS}, "
            f"or unset it to use the default ({DEFAULT_USER_TOOL_VIEW_TTL_SECONDS})."
        ) from exc
    if not 1 <= value <= MAX_USER_TOOL_VIEW_TTL_SECONDS:
        raise ValueError(
            f"{ENV_USER_TOOL_VIEW_TTL_SECONDS}={raw!r} must be from 1 to "
            f"{MAX_USER_TOOL_VIEW_TTL_SECONDS} (one year) seconds."
        )
    return value


USER_TOOL_VIEW_TTL_SECONDS = _parse_user_tool_view_ttl_seconds()

# After a failed view fetch, how long this
# PROCESS waits before a dispatch tries that (user, server) again — a failed
# fetch does not advance ``checked_at``, so without it an upstream that
# swallows packets would cost every turn (and every nested consult run) the
# whole fetch timeout. A plain constant, not an env var.
USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS = 300
# The ``tools/list`` timeout for a view fetch — shorter than
# ``backend.mcp_client.manifest.DEFAULT_TIMEOUT_S`` (10 s): it runs before a turn's
# tool loop, and a failure only means "no narrowing this turn".
USER_TOOL_VIEW_FETCH_TIMEOUT_SECONDS = 5.0

# OAuth discovery and dynamic client registration for MCP servers
# (``backend/oauth/discovery.py``). Every metadata or registration
# request is bounded: a whole-request deadline (connect + headers + body —
# a slow-drip body cannot hold an admin's save open longer), a response-size
# cap (metadata documents are small; a larger answer is refused, never
# buffered), and at most a few redirects, each only to the same origin.
# Plain constants, not env vars.
OAUTH_DISCOVERY_TIMEOUT_SECONDS = 5.0
OAUTH_DISCOVERY_MAX_RESPONSE_BYTES = 64 * 1024
OAUTH_DISCOVERY_MAX_REDIRECTS = 3
# At most this many of a protected resource's ``authorization_servers`` are
# tried, in order — a metadata document listing hundreds
# cannot turn one save into hundreds of requests.
OAUTH_DISCOVERY_MAX_AUTHORIZATION_SERVERS = 3
# The token endpoint (``backend.oauth.protocol.post_token_request``
# — the code exchange and the refresh): its reply is read up to this many
# bytes, like a discovery document, and a larger one is refused as
# unreadable, never buffered. An ``expires_in`` above this many seconds (ten
# years) is capped — ``timedelta`` overflows on absurd values — and one <= 0
# is ignored (stored as no expiry) rather than storing an already-expired
# token that every tool call would try to refresh.
OAUTH_TOKEN_MAX_RESPONSE_BYTES = OAUTH_DISCOVERY_MAX_RESPONSE_BYTES
OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS = 10 * 365 * 24 * 60 * 60
# An error message assembled from upstream answers (several issuers' failures,
# a registration's ``error_description``) is cut to this many characters.
OAUTH_DISCOVERY_MAX_ERROR_CHARS = 1000
# The ``client_name`` CollHive registers itself under (RFC 7591 §2) — what the
# authorization server shows an employee on its consent screen.
OAUTH_DCR_CLIENT_NAME = "CollHive"
# PKCE (RFC 7636): random bytes behind a ``code_verifier``. 48 bytes give a
# 64-character base64url verifier — inside RFC 7636 §4.1's 43..128 range.
PKCE_CODE_VERIFIER_BYTES = 48

# Admin Users list/search pagination.
# Unbounded before this: both GET /api/admin/users and the list_users
# tool returned every row on every call — on a real workforce the tool
# result alone can dominate the admin assistant's context window, and the
# page re-fetched the whole table on every search-debounce tick.
LIST_USERS_DEFAULT_LIMIT = 50
LIST_USERS_MAX_LIMIT = 200

# Admin group member-candidate listing (GET /api/admin/groups/{id}/member-candidates and the
# list_group_member_candidates tool).
GROUP_MEMBER_CANDIDATES_DEFAULT_LIMIT = 50
GROUP_MEMBER_CANDIDATES_MAX_LIMIT = 200

# Local-login rate limiting — in-process (mirrors
# the precedent already documented on WEBHOOK_RATE_LIMIT_PER_MINUTE /
# backend/api/relay_registry.py: a shared Redis-backed limiter is deferred;
# multi-worker exactness is a known, accepted limitation for this
# single-tenant deployment shape). Two independent fixed-window counters —
# by normalized email and by client IP — either one tripping blocks the
# attempt.
LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS = 5
LOGIN_RATE_LIMIT_PER_EMAIL_WINDOW_SECONDS = 300
LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS = 20
LOGIN_RATE_LIMIT_PER_IP_WINDOW_SECONDS = 300

# Trusted-proxy allowlist passed to uvicorn as `--forwarded-allow-ips`
# (backend/docker-entrypoint.sh) so `request.client.host` — what the local-
# login rate limiter above keys its per-IP bucket on — is populated from
# X-Forwarded-For rather than always reading the reverse proxy's own
# address. Not read anywhere in Python; uvicorn
# reads the env var directly via the entrypoint script. Default matches
# uvicorn's own default (loopback only — safe with no proxy in front).
# See DEPLOYMENT.md for what to set this to behind the shipped Caddy proxy.
ENV_FORWARDED_ALLOW_IPS = "FORWARDED_ALLOW_IPS"
DEFAULT_FORWARDED_ALLOW_IPS = "127.0.0.1"

# ---------------------------------------------------------------------------
# Multi-step Subagent Execution
# ---------------------------------------------------------------------------

# Per-persona tool-call limits. Each persona carries an optional
# HARD limit (`personas.tool_call_hard_limit`, NULL = off = unlimited since
# migration 0147) and an optional SOFT limit (`personas.tool_call_soft_limit`,
# NULL = never ask). A chat turn runs under the LOWEST set hard and the lowest
# soft limit across the conversation's selected personas (`backend/agents/
# tool_limits.py::effective_tool_call_limits` — the one function that decides
# it); the hard limit is enforced via pydantic_ai.usage.UsageLimits(tool_calls_limit=...)
# and the chokepoint's shared-budget check; the soft limit pauses the
# loop once per answer to ask the employee whether to continue. See
# ARCHITECTURE.md's "Multi-step Subagent Execution" section for the design.
# The default replaced the old global cap (MAX_TOOL_CALLS_PER_TURN = 5).
# No longer a persona's default (a new persona's chat hard limit is
# NULL = off); it is what a budget-less direct call with no persona to read
# falls back to, and what migration 0147's downgrade restores for an off limit.
DEFAULT_TOOL_CALL_HARD_LIMIT = 10
# A new persona's AUTOMATION-step hard limit
# (`personas.automation_tool_call_hard_limit`, migration 0147; NULL = off).
DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT = 50
# The highest hard limit a persona may set, chat or automation, and the
# highest soft one (migration 0147's CHECKs and the service's 422 share it;
# raised 50 -> 100).
TOOL_CALL_HARD_LIMIT_MAX = 100
# "Unlimited" means unlimited SUCCESSFUL tool calls;
# failed calls IN A ROW stay bounded by a per-persona setting
# (`personas.tool_failure_retry_limit`, migration 0147): 1..
# `TOOL_FAILURE_RETRY_LIMIT_MAX`, default `DEFAULT_TOOL_FAILURE_RETRY_LIMIT`
# for a new and an existing persona. pydantic-ai's per-tool `Tool.max_retries`
# is set to this limit + 1, so the engine's own ceiling can never fire first.
DEFAULT_TOOL_FAILURE_RETRY_LIMIT = 10
TOOL_FAILURE_RETRY_LIMIT_MAX = 100
# The soft-limit "Continue?"
# question has NO time limit - the turn pauses, holding no task, and waits for
# the employee (or a Stop, or a new prompt) for as long as it takes.

# Each model's retry policy for a temporary failure
# (`llm_models.max_retries`, `honor_retry_after`, `retry_after_max_seconds`,
# `retry_wait_strategy`, `retry_fixed_wait_seconds`; migration 0131). The
# defaults are the columns' own; the bounds are both the migration's CHECKs
# and `backend.services.llm_models.validate_retry_settings`'s 422.
DEFAULT_LLM_MAX_RETRIES = 3
LLM_MAX_RETRIES_MIN = 0
LLM_MAX_RETRIES_MAX = 20
DEFAULT_HONOR_RETRY_AFTER = True
DEFAULT_RETRY_AFTER_MAX_SECONDS = 120
RETRY_AFTER_MAX_SECONDS_MIN = 1
RETRY_AFTER_MAX_SECONDS_MAX = 3600
DEFAULT_RETRY_FIXED_WAIT_SECONDS = 5
RETRY_FIXED_WAIT_SECONDS_MIN = 1
RETRY_FIXED_WAIT_SECONDS_MAX = 300
# A sixth setting, `llm_models.output_retries` (migration 0161):
# how many times pydantic-ai re-asks THIS model when its reply is not the
# output the call required (prose where a tool call was required) before it
# gives up. 2 is pydantic-ai's own default and what every agent here was built
# with, so behaviour is unchanged until an admin edits it. 0 = no re-ask. It
# sets the OUTPUT retry budget only; the agents' `retries=2`, which also
# governs tool retries (`_tool_loop_request_limit`), is not touched.
DEFAULT_LLM_OUTPUT_RETRIES = 2
LLM_OUTPUT_RETRIES_MIN = 0
LLM_OUTPUT_RETRIES_MAX = 5

# A model's optional "Max output tokens" (`llm_models.
# max_output_tokens`, migration 0148): NULL = send no `max_tokens` (the
# provider's default); a number is sent as `max_tokens` on every call to that
# model. Bounds are the migration's CHECK and the 422. The ceiling is generous
# (today's largest output windows are ~128k tokens) so a future model never
# needs a code change, while still refusing a typo such as an extra digit
# group.
MAX_OUTPUT_TOKENS_MIN = 1
MAX_OUTPUT_TOKENS_MAX = 1_000_000

# A model's optional "Thinking budget (tokens)" (`llm_models.
# thinking_budget_tokens`, migration 0174): NULL = send the thinking level only
# (today's behaviour); a number caps the reasoning in the provider's own form
# (`backend/providers/thinking_budget.py`). The column's CHECK is only `> 0`;
# the ceiling below is the 422's, so a typo never overflows the INTEGER column,
# and equals Max output tokens' (the budget must stay under that cap anyway).
THINKING_BUDGET_TOKENS_MIN = 1
THINKING_BUDGET_TOKENS_MAX = MAX_OUTPUT_TOKENS_MAX
# Anthropic rejects a `budget_tokens` below this (extended thinking's documented
# minimum), so the 422 refuses it for an Anthropic model instead of the call
# failing later. Other providers' floors vary by model and are not enforced.
ANTHROPIC_THINKING_BUDGET_MIN = 1024

# Pydantic-ai raises `UnexpectedModelBehavior` with this text when
# a model's reply ended on the token limit (`finish_reason == 'length'`) with no
# usable output (all thinking, or empty). pydantic-ai 2.55 has no dedicated
# subclass or signal on the exception for it (`IncompleteToolCall` is the other
# length stop, mid tool call, and is not covered), so the engine recognises it
# by this stable fragment of the message (`_agent_graph.py`); a unit test pins it
# against the installed library's real exception.
MODEL_OUTPUT_LIMIT_MARKER = "exceeded before any response was generated"
# The failure kind recorded on the trace rows (`llm_step_models`, `llm_fallback`)
# and carried by the exhausted `LLMTransientError`.
FAILURE_KIND_OUTPUT_LIMIT = "output_limit"
# The model exhausted pydantic-ai's output retries.
FAILURE_KIND_OUTPUT_RETRIES = "output_retries"

# What the outer persona's model reads after a consulted persona's answer that
# was cut off (consult): appended to the consult's result.
CONSULT_CUT_OFF_NOTE = (
    "[Note: this answer was cut off — the consulted persona's model reached its "
    "length limit, so the text above is incomplete. Say so rather than presenting "
    "it as complete.]"
)
# The `instructions=` of a Continue call: the persona's own prompt
# comes first; this closes it. The call has the conversation's text and the
# prompt's attachments only — NOT the tool results the first attempt gathered
# (a failed turn's Continue, is a separate path: `resume_of`) — so it
# must not invent what those held.
CONTINUE_ANSWER_INSTRUCTION = (
    "Your previous answer was cut off because you reached your length limit. "
    "Carry on writing it exactly where it stopped: begin with the exact next "
    "characters — continue mid-word if it was cut in the middle of a word, start "
    "with a space if the next word begins a new one. Do not repeat anything "
    "already written, do not greet, apologise or mention the cut-off, and do not "
    "start over. Continue in the same language, format and tone, mid-sentence if "
    "that is where it ended. Never invent facts, figures, names or items that are "
    "not present in this conversation. If the rest of the answer depends on tool "
    "results that are no longer available to you, finish only what can be said "
    "from the conversation and say plainly that the user should ask again (or "
    "use Retry) for the rest."
)
# The one fixed formatting hint every answering prompt ends
# with — the persona subagent's tool loop, the tool-less run (a Continue, a
# gathered-results final call included) and the step-limit synthesis. (The
# Admin Assistant's prompt ends with it too.) The clients
# draw an answer as Markdown (headings, lists, tables, links) and never load
# an image or draw raw HTML, so the model is told to stay inside that. A
# persona's own prompt can still ask for something else: this is the LAST rule
# of the prompt it closes (a Continue call appends CONTINUE_ANSWER_INSTRUCTION after it).
MARKDOWN_FORMAT_INSTRUCTION = (
    "Format answers with Markdown where it helps: headings for sections, tables "
    "for tabular data, lists for steps. Never use raw HTML or images."
)
# The answer detail level (``users.detail_level`` / ``groups.detail_level``): one fixed sentence
# per level, added to an answering prompt right before MARKDOWN_FORMAT_INSTRUCTION (nothing when
# no level is set, so an unset prompt is byte-identical). Keyed by ``DetailLevel`` value.
DETAIL_LEVEL_INSTRUCTIONS: dict[str, str] = {
    "plain": (
        "Write for a reader who is not technical: use everyday words, summarise tool "
        "results instead of quoting raw data, field names, codes or command output, and "
        "explain any term you must use. Still say plainly when something failed or could "
        "not be done."
    ),
    "balanced": (
        "Write for a reader who is comfortable with some technical detail: lead with the "
        "answer in plain words, then include the key technical specifics (names, values, "
        "short output) where they help."
    ),
    "technical": (
        "Write for a technical reader: include exact names, values, identifiers, error "
        "messages and relevant command output, and skip basic explanations."
    ),
}


def detail_level_instruction(level: str | None) -> str:
    """The prompt sentence for an effective detail level; ``""`` when none is set."""
    return DETAIL_LEVEL_INSTRUCTIONS[level] if level else ""


# The user turn that follows the partial answer in a Continue call.
CONTINUE_ANSWER_USER_TURN = "Continue exactly where you stopped."

# A model's optional "Max tool result size"
# (`llm_models.max_tool_result_chars`, migration 0150): how many CHARACTERS of
# one tool result reach the model that made the call; the full result stays in
# the trace. NULL = automatic: `TOOL_RESULT_AUTO_CONTEXT_SHARE` of the model's
# context window, converted to characters at `CHARS_PER_TOKEN` (a rule-of-thumb
# average for English text and JSON; the cut is a size guard, not a billing
# figure) and clamped to `TOOL_RESULT_AUTO_MIN_CHARS`..`_MAX_CHARS`;
# `TOOL_RESULT_AUTO_NO_WINDOW_CHARS` when the context window is not set.
# A set value overrides it within `TOOL_RESULT_CHARS_MIN`..`_MAX` (the
# migration's CHECK and the 422) and below the context window's own character
# equivalent. Characters, not bytes: the model's budget is tokens, which follow
# characters; a byte limit would cut multi-byte text short for no reason and
# could split a character. "KB" in the UI and in the cut marker is 1024
# characters.
CHARS_PER_TOKEN = 4

# The conversation's history is sized in tokens. `CHARS_PER_TOKEN`
# above is the estimate until a previous prompt's measured usage replaces it
# (`backend.agents._history.ratio_from_calls`): a measured ratio outside
# `CHARS_PER_TOKEN_MIN`..`_MAX` is treated as no measurement. `ANSWER_RESERVE_TOKENS`
# is the room a call keeps for the model's answer when its model has no
# "max output tokens" set. `system_config.history_max_tokens` is the cost cap on
# the candidate history (admin-set); `HISTORY_LOAD_CHUNK` is how many messages
# the loader reads and decrypts at a time while it fills the cap.
ANSWER_RESERVE_TOKENS = 4096
# The Supervisor's routing call (the priciest model, run every turn
# with two or more personas) gets the rolling summary plus only this many of the
# latest messages - recent turns pick a persona, and a long history only dilutes
# the signal and re-pays for itself. Not an admin setting.
ROUTING_HISTORY_MESSAGES = 6
CHARS_PER_TOKEN_MIN = 1.0
CHARS_PER_TOKEN_MAX = 10.0
DEFAULT_HISTORY_MAX_TOKENS = 16000
HISTORY_MAX_TOKENS_MIN = 1
HISTORY_MAX_TOKENS_MAX = 2_147_483_647  # the INTEGER column's ceiling
HISTORY_LOAD_CHUNK = 50
# At most this many unreadable messages are NAMED (their ids in the
# WARNING, their sequences in the `history_fit` payload); the count is always whole.
HISTORY_SKIPPED_REPORT_MAX = 50
# The rolling summary of the messages a call could not carry.
# `system_config.summary_max_tokens` caps the summary's size (an answer cap on the
# summariser's call, and the size the summary counts for in the history fit);
# `summarise_older_messages` is the switch (on by default). `SUMMARY_BATCH_MAX`
# is the most batches of dropped messages one update reads (each batch fits the
# summariser's window); what is left over is summarised by the next turn.
DEFAULT_SUMMARY_MAX_TOKENS = 2000
SUMMARY_MAX_TOKENS_MIN = 1
SUMMARY_MAX_TOKENS_MAX = 2_147_483_647  # the INTEGER column's ceiling
SUMMARY_BATCH_MAX = 4
# The summariser's temperature: low, it is reporting what was said.
SUMMARY_TEMPERATURE = 0.2
TOOL_RESULT_AUTO_CONTEXT_SHARE = 0.05
TOOL_RESULT_AUTO_MIN_CHARS = 4 * 1024
TOOL_RESULT_AUTO_MAX_CHARS = 64 * 1024
TOOL_RESULT_AUTO_NO_WINDOW_CHARS = 16 * 1024
TOOL_RESULT_CHARS_MIN = 1024
TOOL_RESULT_CHARS_MAX = 4 * 1024 * 1024
# Share of the limit a cut text keeps from its start (the rest, its end).
TOOL_RESULT_HEAD_SHARE = (2, 3)
# `read_more`: the tool's reserved name, and the most results one
# answer may hold in memory for it (older ones are dropped, oldest first).
READ_MORE_TOOL_NAME = "read_more"
READ_MORE_MAX_STORED_RESULTS = 32
# Compacting old tool results inside one answer. Before each model
# request of a tool loop the context is estimated; past this
# share of the CALLED model's context window, old results the model has already
# answered are replaced by short stubs pointing at `read_more`, oldest first,
# until it is back under. No recorded window: nothing is compacted.
TOOL_LOOP_COMPACT_CONTEXT_SHARE = 0.6
# The newest tool results of an answer are never compacted (the current round's
# results are never eligible either: the model has not answered them yet).
TOOL_LOOP_COMPACT_KEEP_NEWEST = 2

# The wait rules shared by both retry levels (the provider
# client's transport and the engine's run loop; `backend/providers/
# retry_policy.py`). `exponential_jitter` is full jitter: the wait before the
# n-th retry is uniform(0, min(CAP, BASE * 2**(n-1))) seconds.
LLM_RETRY_BACKOFF_BASE_S = 1.0
LLM_RETRY_BACKOFF_CAP_S = 60.0
# The HTTP statuses a model call retries (the temporary set, plus 529 —
# Anthropic's `overloaded_error` as a real HTTP reply). Any other status is
# permanent: never retried, straight to the backups.
LLM_TEMPORARY_HTTP_STATUSES = frozenset({429, 502, 503, 504, 529})
# The rate-limit headers an `llm_retrying` trace row records for Detailed
# view (`rate_limit`: {retry_after, remaining, reset, reset_at}). The
# remaining/reset tuples below are PARALLEL: index i of one pairs with index
# i of the other, and an exhausted quota (a `*-remaining` of 0
# whose paired `*-reset` parses) counts as a requested wait when no
# Retry-After was sent — `backend.providers.retry_policy.requested_wait`.
# A bounded allow-list, each value cut to LLM_RATE_LIMIT_HEADER_MAX_CHARS.
LLM_RATE_LIMIT_RETRY_AFTER_HEADERS = ("retry-after-ms", "retry-after")
LLM_RATE_LIMIT_REMAINING_HEADERS = (
    "x-ratelimit-remaining",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-remaining-tokens",
    "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-tokens-remaining",
    "anthropic-ratelimit-input-tokens-remaining",
    "anthropic-ratelimit-output-tokens-remaining",
)
LLM_RATE_LIMIT_RESET_HEADERS = (
    "x-ratelimit-reset",
    "x-ratelimit-reset-requests",
    "x-ratelimit-reset-tokens",
    "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-reset",
    "anthropic-ratelimit-input-tokens-reset",
    "anthropic-ratelimit-output-tokens-reset",
)
LLM_RATE_LIMIT_HEADER_MAX_CHARS = 64
# How a reset header's plain number is read: at or above the
# first an epoch in milliseconds, at or above the second an epoch in
# seconds, below it seconds from now. A reset further away than the last
# is garbage (an overflow) and is ignored.
LLM_RATE_LIMIT_RESET_EPOCH_MS_MIN = 10**12
LLM_RATE_LIMIT_RESET_EPOCH_S_MIN = 10**9
LLM_RATE_LIMIT_RESET_MAX_SECONDS = 366 * 24 * 3600

# The Admin MCP Assistant's own tool-loop cap (`backend/admin_agent/agent.py`)
# — the old global MAX_TOOL_CALLS_PER_TURN, unchanged: the
# Admin Assistant is not a persona and has no per-persona limits.
ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN = 5

# The repeat-call guard. Within one PersonaSubagent run, the
# Nth call to the same (MCP server, tool) with the same normalised arguments
# as an earlier SUCCESSFUL call: the 2nd is replayed (a read tool) or refused
# (a write tool) without reaching the MCP server, and this one ends the loop
# with a tools-free answer from the results already gathered. Every caught
# repeat still counts toward the turn's hard limit. See ARCHITECTURE.md's
# "Multi-step Subagent Execution" section.
REPEAT_CALL_ENDS_LOOP_AT = 3

# Extra model round-trips (beyond "one request per tool call, plus one final
# answer") reserved for output-validation / self-correction retries inside the
# tool loop's UsageLimits(request_limit=...). Mirrors the retry margin already
# baked into LLM_REQUEST_LIMIT for single-call agents.
#
# ⚠️ The request_limit trap (see ARCHITECTURE.md): N tool calls cost N+1 model
# round-trips. If request_limit is left at LLM_REQUEST_LIMIT (5), the engine
# raises UsageLimitExceeded on the 6th request — tool_calls_limit NEVER fires,
# the effective cap silently becomes ~4 calls, and a single output-validation
# retry makes that cap wobble per turn. The tool loop's request_limit MUST be
# derived as `<the turn's effective hard limit> + 1 + TOOL_LOOP_REQUEST_HEADROOM`
# (see backend/agents/groups/base.py's `_tool_loop_request_limit`) — never a
# second independent magic number — so a persona's higher hard limit can't
# silently under-provision this headroom.
TOOL_LOOP_REQUEST_HEADROOM = 3

# The `agent_purpose` value the persona subagent's tool loop passes to the
# shared `run_agent_with_retry*` helpers (see `groups/base.py`). Named here
# (rather than a bare string literal at each use site) because
# `_emit_output_validation_retries` (backend/agents/llm.py) branches on it
# for the redaction below — the two call sites must never drift apart.
TOOL_LOOP_AGENT_PURPOSE = "tool_loop"
# The Supervisor's routing call (its model is the audit row's supervisor model).
ROUTE_AGENT_PURPOSE = "route"
# An answer cut off by the model's output limit AFTER some text
# (`ModelResponse.finish_reason == 'length'`, pydantic-ai's normalised value:
# OpenAI/compatible `length`, Anthropic `max_tokens`, Gemini `MAX_TOKENS`, the
# Responses API `max_output_tokens`, ...). The `agent_purpose`s whose run IS a
# final answer: the persona's tool loop (and its tools-free finals), the
# step-limit summary, the Admin Assistant. A title, a routing choice or a
# policy check is never a cut-off answer.
FINAL_ANSWER_AGENT_PURPOSES = frozenset({TOOL_LOOP_AGENT_PURPOSE, "synthesise", "admin_assistant"})

# What an `llm_step_models` trace row's `purpose` names — every
# `agent_purpose` a model-calling wrapper is given (`backend/agents/llm.py`),
# plus `consult`, the step a nested consult run opens (its calls keep the
# tool loop's `agent_purpose`, which the redaction keys on). Closed:
# `backend/tests/unit/test_model_step_purposes.py` fails on a wrapper call
# whose purpose is not here, and the Detailed view labels (chat-core's
# `modelLabels.ts`) name each one.
CONSULT_STEP_PURPOSE = "consult"
# The Answer check's one model call (``backend/services/answer_checks.py``).
ANSWER_CHECK_AGENT_PURPOSE = "answer_check"
# The "Improve my prompt" model call (``backend/services/prompt_improvement.py``).
PROMPT_IMPROVEMENT_AGENT_PURPOSE = "prompt_improvement"
# The name statistics (spend by persona) and the audit log give the rows of these calls, which
# name no persona.
PROMPT_IMPROVEMENT_AUDIT_LABEL = "Prompt improvement"
MODEL_STEP_PURPOSES = frozenset(
    {
        "route",
        "policy_guard",
        TOOL_LOOP_AGENT_PURPOSE,
        CONSULT_STEP_PURPOSE,
        "synthesise",
        "title_generation",
        "conversation_summary",
        "admin_assistant",
        "skill_description_draft",
        "wrapper_discovery",
        "operation_autofill",
        ANSWER_CHECK_AGENT_PURPOSE,
        PROMPT_IMPROVEMENT_AGENT_PURPOSE,
    }
)

# The usage of a turn (tokens and an estimated cost) counts every
# model call the turn made. The title is not part of the answer, so its calls
# are left out of the per-call list and of every total (``usage_cost``).
USAGE_EXCLUDED_AGENT_PURPOSES = frozenset({"title_generation"})

# --- The Answer check (backend/services/answer_checks.py) ---------------------------
# A claim older than this is abandoned (its worker died): the next click takes it over.
ANSWER_CHECK_CLAIM_TIMEOUT_SECONDS = 600
# What the reviewer may report, and how much of the evidence it is given.
ANSWER_CHECK_MAX_ISSUES = 20
ANSWER_CHECK_MAX_QUOTE_CHARS = 300
ANSWER_CHECK_MAX_PROBLEM_CHARS = 500
# All tool results together, in characters; past it a note says results were left out.
ANSWER_CHECK_MAX_EVIDENCE_CHARS = 60000
ANSWER_CHECK_TEMPERATURE = 0.0

# --- Improve my prompt (backend/services/prompt_improvement.py) ---------------------
# The changes list: at most this many lines, each cut to this many characters.
PROMPT_IMPROVEMENT_MAX_CHANGES = 8
PROMPT_IMPROVEMENT_MAX_CHANGE_CHARS = 160
# The longest draft taken, in characters (the composer itself has no limit); a draft the
# model's window cannot carry is refused too (``prompt_too_long``).
PROMPT_IMPROVEMENT_MAX_DRAFT_CHARS = 20000
# The recent conversation shown to the model: the last messages, each cut, within a total.
PROMPT_IMPROVEMENT_HISTORY_MESSAGES = 8
PROMPT_IMPROVEMENT_HISTORY_MESSAGE_CHARS = 1500
PROMPT_IMPROVEMENT_HISTORY_TOTAL_CHARS = 8000
# The summary of older messages, cut to this many characters.
PROMPT_IMPROVEMENT_SUMMARY_CHARS = 4000
# The attached files named to the model, and the longest name.
PROMPT_IMPROVEMENT_MAX_FILES = 20
PROMPT_IMPROVEMENT_FILE_NAME_CHARS = 120
# The personas' descriptions, each cut; at most this many personas named.
PROMPT_IMPROVEMENT_PERSONA_DESCRIPTION_CHARS = 500
# A model whose window is known is given at most this share of it, in characters.
PROMPT_IMPROVEMENT_WINDOW_SHARE = 0.5
PROMPT_IMPROVEMENT_TEMPERATURE = 0.3
# The open Studio page named to the Assistant's call (a path), cut to this many characters.
PROMPT_IMPROVEMENT_PAGE_CHARS = 200
# The cost columns of ``audit_tool_calls`` are NUMERIC(18, 8); a
# call's cost is rounded to this many decimals before it is summed, so the
# total always equals the sum of the per-call costs shown in the breakdown.
USAGE_COST_DECIMALS = 8
# The price rates are USD per 1000 tokens.
USAGE_TOKENS_PER_PRICE_UNIT = 1000

# ---------------------------------------------------------------------------
# Skill-name redaction in trace feedback
# ---------------------------------------------------------------------------

# `_build_required_args_validator` (groups/base.py) raises `ModelRetry` with
# the tool's own name in the message — BEFORE the chokepoint's
# `check_access` runs for that call. The loop is only offered the run's own
# reachable, non-profile-denied tools, but the employee's access
# can lapse mid-turn, so the named tool may no longer be reachable. The
# model needs that name to self-correct (the ModelRetry text itself is
# untouched), but `_emit_output_validation_retries` must never persist it
# into a trace event an employee can read (live-streamed, and returned on
# conversation reload regardless of detailed-view mode — see UX.md
# §Skill-name Redaction). This marker replaces `feedback` in the persisted
# `output_validation_retry` event whenever `agent_purpose ==
# TOOL_LOOP_AGENT_PURPOSE`; the full text is still logged server-side
# (admin-only, not user-reachable).
REDACTED_TOOL_LOOP_FEEDBACK = "[redacted — tool-loop validation feedback is not shown to users]"

# ---------------------------------------------------------------------------
# Persona handoff — consult_persona (invariants I1-I7)
# ---------------------------------------------------------------------------

# Hard cap (I4) on how many times a single turn's tool loop may dispatch
# `consult_persona`, regardless of target or outcome (a denied/refused
# attempt still counts — see `PersonaSubagent._check_consult_guards`). One
# handoff, never nested: the consulted persona's own `PersonaSubagent.run` is
# always invoked with `consultable=()`, so `consult_persona` is never even
# registered as a tool for it — a consulted persona cannot itself consult.
MAX_HANDOFFS_PER_TURN = 1

# The model-facing tool name AND the `audit_tool_call_steps.skill_name` /
# `mcp_tool` sentinel written for a consult attempt (`groups/base.py`) — a
# consult is not a real MCP dispatch, so there is no genuine skill/tool name
# to record; this constant is what admins see instead in Audit Logs.
CONSULT_PERSONA_TOOL_NAME = "consult_persona"

# Security: `PersonaSubagent._execute_consult_call`'s
# generic `except Exception` branch used to persist `str(exc)` into the
# TraceEventType.ERROR payload and `_summarize(exc)` (also `str(exc)`,
# truncated) into the `audit_tool_call_steps` step row — both are rendered
# to the employee (TracePanel) / readable by the employee's own conversation
# reload, not admin-only. A nested run's own tool loop can raise an
# exception whose message embeds the NESTED skill's own name (e.g.
# pydantic-ai's `UnexpectedModelBehavior` after a required-args `ModelRetry`
# exhausts its retries: "Tool 'top-secret-payroll-skill' exceeded max
# retries") — a skill the outer employee was never shown and may have no
# access to. This constant replaces any such text in BOTH the trace payload
# and the step row; the real `str(exc)` is logged server-side only
# (`logger.exception`), never persisted to a reader-visible row. Same
# posture as `REDACTED_TOOL_LOOP_FEEDBACK` above, applied to a different
# emission site.
#
# Availability: reuses the SAME string: a NESTED run's
# own exception used to be re-raised, ending the OUTER turn entirely (e.g. a
# persona whose backing group has zero enabled skills — exactly what
# `create_persona` produces on day one — raised `NoSkillsConfiguredError`,
# and the outer turn's error message blamed the *routed* persona, not the
# consulted one). Every non-security nested exception (anything other than
# `RBACDeniedError`, `AutonomyCeilingError`, `UndeclaredToolError` — those
# stay fatal, per I2) is now converted into this plain string as
# `consult_persona`'s own tool RESULT (not just the trace/step text), so
# the outer model's turn continues and can relay the failure honestly in
# its own words instead of the whole turn dying.
CONSULT_PERSONA_GENERIC_ERROR = "The consulted persona could not complete this request."

# The admin blueprint composer's
# webhook-add/remove confirm gate (backend/services/automation_blueprints_
# admin.py::save_blueprint_graph) used to be classified frontend-side by
# substring-matching the ConflictError's human-readable prose, unpinned by
# any test — a rephrase of that prose would silently misclassify the 409
# as a plain version conflict, whose only action is a destructive Reload
# that discards the whole unsaved graph. The ConflictError's `detail` now
# carries these as a structured, stable marker (`{"code":
# CONFIRM_REQUIRED_CODE, "flag": CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION |
# CONFIRM_FLAG_TRIGGER_WEBHOOK_REMOVAL, "affected_instances": int,
# "message": str}`) instead — `packages/chat-ui/src/useAutomationDraft.ts`
# keys on `detail.code`/`detail.flag`, never on prose.
CONFIRM_REQUIRED_CODE = "confirm_required"
CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION = "confirm_trigger_webhook_addition"
CONFIRM_FLAG_TRIGGER_WEBHOOK_REMOVAL = "confirm_trigger_webhook_removal"

# ---------------------------------------------------------------------------
# Process roles — splits the background loops
# from the web (HTTP) tier behind process roles, so the backend image can
# run as an all-in-one process (today's default), a web-only tier (scaled to
# N replicas, zero loops), or a dedicated worker (loops only, no HTTP). See
# `backend/process_role.py` (parses + validates these two) and
# ARCHITECTURE.md's "Process roles" section.
# ---------------------------------------------------------------------------

# all   — HTTP + every background loop (today's behaviour; dev and
#         single-container installs; docker-compose.prod.yml's shipped
#         default — the var is unset, which resolves to this).
# web   — HTTP only, zero background loops. Safe to scale to N replicas.
# worker — background loops only (per WORKER_ROLES below), no HTTP server.
# Sandbox-runner — the sandbox runner's API only:
#         `python -m backend.sandbox_runner`, the only holder of the Docker
#         socket, no database, no public routes, none of the loops above.
ENV_PROCESS_ROLE = "PROCESS_ROLE"
DEFAULT_PROCESS_ROLE = "all"

# Comma-separated subset of {"housekeeping", "scheduler", "orchestrator"} —
# which loop GROUPS a `worker`-role process runs (`orchestrator`: environment
# image builds and tests, not in the default below). Read
# ONLY when PROCESS_ROLE=worker; ignored (every loop group always runs) in
# `all` mode, and irrelevant (no loop runs) in `web` mode. The default is
# housekeeping + scheduler, so an operator who sets
# PROCESS_ROLE=worker but forgets WORKER_ROLES gets the pre-split behaviour
# (everything running somewhere) rather than silently running nothing.
ENV_WORKER_ROLES = "WORKER_ROLES"
DEFAULT_WORKER_ROLES = "housekeeping,scheduler"

# Fixed key for the session-level `pg_try_advisory_lock`/`pg_advisory_unlock`
# that elects exactly one housekeeping leader — the manifest
# refresher + the four reapers are NOT multi-instance-safe (see
# ARCHITECTURE.md), so at most one process may run them at a time, whether
# that's a lone `all`-mode backend, a dedicated `worker`, or (transiently,
# during a rolling deploy) several candidates racing for the lock. An
# arbitrary fixed bigint, chosen independently of
# `backend/services/_automations_lock.py::_advisory_lock_key` (which hashes
# a UUID INTO the full signed-63-bit range via `instance_id.int &
# 0x7FFFFFFFFFFFFFFF` — uniform over that whole range, not concentrated in
# any "dense" region, so no fixed literal is more or less likely to collide
# with a given automation's key than any other value would be: about 1 in
# 2**63, i.e. negligible regardless of which literal is picked here). The
# only realistic way to collide with THIS constant specifically is another
# piece of code reusing this exact literal for an unrelated advisory lock —
# grep before reusing it for anything else.
HOUSEKEEPING_LEADER_LOCK_KEY = 238_570_002_384

# The `classid` of the two-int `pg_advisory_xact_lock(classid, objid)` that
# serializes writes of one model setting's model list
# (`backend/services/model_settings.py::list_lock_key`; the objid is a
# 32-bit hash of the owner). The two-int form is a separate key space from
# the single-bigint locks above, so neither can collide with this one; a
# 32-bit objid collision between two owners only serializes two unrelated
# writes, never skips a lock. Grep before reusing this literal.
BACKUP_LIST_LOCK_CLASS = 750_002

# How often a non-leader instance polls to try to take over the
# housekeeping leader lock once it's free. Not env-tunable —
# an implementation detail of the retry loop (mirrors
# `backend/db/startup_probe.py`'s own non-tunable backoff constants), not a
# knob operators need.
HOUSEKEEPING_LEADER_POLL_SECONDS = 5.0

# In `web` mode (zero in-process loops), how long to wait with no
# housekeeping leader visible before logging one WARNING telling the
# operator no worker appears to be running housekeeping — a
# deployment that forgot the `worker` service otherwise fails silently:
# manifest refreshes, OAuth-consent/native-auth-code/automation-run reaping,
# and conversation retention just never happen, with nothing in the logs to
# say so. Not env-tunable — same posture as `LOOP_SHUTDOWN_TIMEOUT_SECONDS`
# above: an implementation-level constant, not an operator knob. Tests that
# need a faster loop pass it directly to the checking function rather than
# monkeypatching this module constant.
WEB_MODE_HOUSEKEEPING_WARN_SECONDS = 60.0

# `backend/worker.py`'s bounded wait for `_run_housekeeping_group`'s own
# `ready` signal before logging "Worker ready." (see that function's own docstring for what the
# signal
# means and, just as importantly, what it deliberately does NOT wait
# for). Short: the signal fires as soon as the group task has taken its
# first real action (an acquire attempt succeeding or its first logged
# retry) — not env-tunable, an implementation detail of how long this
# module is willing to delay its own readiness log for that one
# scheduling guarantee, not an operator knob.
WORKER_READY_WAIT_SECONDS = 5.0

# Process-wide SQLAlchemy engine pool sizing. Both env-tunable so an operator can override directly;
# an EXPLICIT `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` always wins over the
# role-computed default below (`backend/db/session.py::_resolve_pool_size`)
# — a process that sets neither var falls back to the computed default,
# never to bare SQLAlchemy `QueuePool` defaults any more (see below for
# why `all`/`web` mode's default is computed from RUN_CONCURRENCY_LIMIT).
ENV_DB_POOL_SIZE = "DB_POOL_SIZE"
DEFAULT_DB_POOL_SIZE = 5
ENV_DB_MAX_OVERFLOW = "DB_MAX_OVERFLOW"
DEFAULT_DB_MAX_OVERFLOW = 10

# Manual/webhook run concurrency (an
# operator-tunable env var, decision 2026-09-08). Bounds how
# many automation runs ANY ONE PROCESS may have in flight at once —
# checked FIRST, before any DB work, in
# `backend.automations.manual_run.start_manual_run`. This is the PRIMARY
# defense against pool exhaustion:, one run holds ONE pool
# connection for its whole duration (including the model call) instead of
# releasing at every `commit()`, so with no cap, the 16th concurrent
# "Run now"/webhook trigger on one replica used to raise
# `sqlalchemy.exc.TimeoutError` straight out of the request handler
# instead of a clean, retryable rejection. Beyond this many concurrent
# runs, `start_manual_run` raises `TooManyRunsInFlightError`
# (`backend/services/errors.py`) — translated to 429 by both
# `backend/api/automations.py` and `backend/api/automation_webhooks.py`.
#
# Resolved (and validated) HERE, at import — unlike most env vars in this
# file, which stay plain `ENV_`/`DEFAULT_` pairs for their one call site
# to read with `env_str`/`env_int`/`env_float`/`env_bool` itself (never a bare
# `os.environ.get(...)`). Deliberately different here
# because this ONE value already has TWO independent consumers that must
# agree on the IDENTICAL resolved integer: this module's own pool-sizing
# rule below (`DB_POOL_SIZE = RUN_CONCURRENCY_LIMIT + POOL_HEADROOM`,
# applied in `backend/db/session.py::_resolve_pool_size`) and
# `backend.automations.manual_run.start_manual_run`'s admission check.
# Resolving it once, here, is the single-source-of-truth analogue of what
# this constant already was (a bare literal `= 8`) — an operator who sets
# `RUN_CONCURRENCY_LIMIT=20` gets a pool sized for 20 AND an admission
# check that allows 20, never two different numbers from two independent
# parses. Validated `>= 1` at import — mirroring
# `backend/db/session.py::_parse_pool_int`'s own error shape — so a bad
# value fails loudly with ONE clear line naming the offending variable at
# process startup (this module is imported very early by almost
# everything) rather than a bare traceback deep inside whichever consumer
# happens to import it first, or — worse, for `0`/negative, which would
# parse fine as an int — silently making every manual/webhook "Run now"/
# webhook trigger permanently 429 forever with no indication why.
ENV_RUN_CONCURRENCY_LIMIT = "RUN_CONCURRENCY_LIMIT"
DEFAULT_RUN_CONCURRENCY_LIMIT = 8


def _parse_run_concurrency_limit() -> int:
    # env_str (not env_int) here, deliberately: this function keeps its own
    # custom, domain-specific ValueError messages (the >= 1 consequence
    # explanation) rather than env_int's generic one — env_str is the
    # shared "empty/whitespace-only counts as unset" primitive both use.
    raw = env_str(ENV_RUN_CONCURRENCY_LIMIT, None)
    if raw is None:
        return DEFAULT_RUN_CONCURRENCY_LIMIT
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{ENV_RUN_CONCURRENCY_LIMIT}={raw!r} is not a valid integer — set it "
            "to a whole number >= 1, or unset it to use the default "
            f"({DEFAULT_RUN_CONCURRENCY_LIMIT})."
        ) from exc
    if value < 1:
        raise ValueError(
            f"{ENV_RUN_CONCURRENCY_LIMIT}={raw!r} must be >= 1 — a value of 0 or "
            'lower would make every manual/webhook "Run now"/webhook trigger '
            "permanently raise TooManyRunsInFlightError (429)."
        )
    return value


RUN_CONCURRENCY_LIMIT = _parse_run_concurrency_limit()

# Pool headroom for plain HTTP request handling on top of whatever
# held-connection concurrency a role needs — a normal request's own ORM
# session checkout is brief (never blocks for a whole model call), but
# still needs a connection to be available even while every
# `RUN_CONCURRENCY_LIMIT` slot (or every worker loop) is in use.
POOL_HEADROOM = 2

# How many chat turns ONE process runs at
# once (the in-process turn runner's slot cap, `backend/turns/`). A turn over
# it waits in an in-process queue with the prompt's `turn_status` `queued`.
# Resolved and validated ONCE, here at import (the RUN_CONCURRENCY_LIMIT
# pattern above): a bad value fails at startup naming this variable. A turn
# holds no DB connection while it waits on a model, a tool or a sandbox, so
# the slot count is NOT the pool size (see ARCHITECTURE.md "Detached chat
# turns"). Chat runner workers read the same variable per runner process.
ENV_CHAT_RUNNER_CONCURRENCY = "CHAT_RUNNER_CONCURRENCY"
DEFAULT_CHAT_RUNNER_CONCURRENCY = 32


def _parse_chat_runner_concurrency() -> int:
    raw = env_str(ENV_CHAT_RUNNER_CONCURRENCY, None)
    if raw is None:
        return DEFAULT_CHAT_RUNNER_CONCURRENCY
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{ENV_CHAT_RUNNER_CONCURRENCY}={raw!r} is not a valid integer - set it "
            "to a whole number >= 1, or unset it to use the default "
            f"({DEFAULT_CHAT_RUNNER_CONCURRENCY})."
        ) from exc
    if value < 1:
        raise ValueError(
            f"{ENV_CHAT_RUNNER_CONCURRENCY}={raw!r} must be >= 1 - a value of 0 or "
            "lower would leave every chat turn waiting for a slot forever."
        )
    return value


CHAT_RUNNER_CONCURRENCY = _parse_chat_runner_concurrency()

# `system_config.chat_user_running_turns_limit` - how
# many chat turns one user may have running at once across their
# conversations (paused turns do not count). Admin-set, default 5.
DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT = 5
CHAT_USER_RUNNING_TURNS_LIMIT_MIN = 1
CHAT_USER_RUNNING_TURNS_LIMIT_MAX = 100

# `system_config.chat_max_personas_per_turn` - the most personas that may answer ONE chat
# turn, each in its own bubble (the router decides after each answer whether another is
# needed). 1 turns chaining off: a turn is answered by one persona. Admin-set, default 3.
DEFAULT_CHAT_MAX_PERSONAS_PER_TURN = 3
CHAT_MAX_PERSONAS_PER_TURN_MIN = 1
CHAT_MAX_PERSONAS_PER_TURN_MAX = 10
# How much of each earlier persona's answer the router reads when it decides whether another
# persona is needed (characters; a longer answer is cut, its start and end kept apart by a mark).
CHAIN_ROUTER_ANSWER_MAX_CHARS = 4000
# A chained turn starts no new step once the turn has been running this long (seconds, measured
# from the turn's start on the process running it); the chain then ends as if the router had
# said done, with the bubbles already written kept.
CHAT_CHAIN_MAX_SECONDS = 1800

# How long the process shutdown waits for running chat turns to
# save their answer (the telemetry writer's drain pattern) before cancelling
# them; a cancelled turn ends its attempt (Retry at once) but keeps its
# checkpoint, so Continue is offered too.
CHAT_TURN_SHUTDOWN_DRAIN_SECONDS = 2.0

# Sent in the `error` frame / stored as the reply when the user
# stopped the turn between or during tool calls, or while it was queued.
TURN_STOPPED_DETAIL = "You stopped this turn."
TURN_IN_PROGRESS_DETAIL = (
    "This conversation is still working on your last message. Wait for it, or press Stop."
)
SERVER_RESTARTING_DETAIL = "The server is restarting. Try again in a moment."
# What the model is told about a call that was in flight when the turn ended
# without its result (10).
CALL_STOPPED_RESULT = (
    "The user stopped the turn during this call; its result is unknown. It was not sent again."
)
CALL_LOST_RESULT = (
    "The server restarted during this call; its result was lost. It was not sent again."
)
# The desktop app dropped while a local tool
# call was waiting for its result.
CALL_DESKTOP_LOST_RESULT = (
    "The desktop disconnected during this call; its result was lost. It was not sent again."
)
# What a turn waiting for the desktop app is told in the conversation, and the
# detail of a paused turn's closing note.
TURN_NEEDS_DESKTOP_DETAIL = "Needs your desktop - open the CollHive desktop app to continue."
# A paused turn that could not be stored or read back.
PAUSE_UNAVAILABLE_DETAIL = (
    "This turn could not be paused and continued. Retry to run it again from the start."
)

# Pool sizing rule (manual/webhook runs execute on
# the WEB tier's HTTP routes, never on a `worker` process — see
# `backend/automations/manual_run.py`'s own module docstring — and the
# scheduler's claim batch processes its claimed trigger steps
# SEQUENTIALLY inside ONE `held_connection_session`
# (`backend/automations/scheduler.py`), so a `worker` running `scheduler`
# needs held-connection concurrency of exactly 1, not 5). Applied in
# `backend/db/session.py::_resolve_pool_size`, computed AT ENGINE CREATION
# (never by mutating `os.environ` from a different module first):
#
#   `all` / `web` (the tiers that serve HTTP, and therefore run
#   manual/webhook automation triggers — see `RUN_CONCURRENCY_LIMIT`
#   above):
#       DB_POOL_SIZE = RUN_CONCURRENCY_LIMIT + POOL_HEADROOM
#   (a deliberate widening from the bare SQLAlchemy default that `all`
#   mode used before — not an oversight: `all` mode
#   serves the same HTTP + manual/webhook-run traffic `web` mode does, on
#   top of running its own in-process loops, which need only the tiny
#   `worker`-shaped amount below and are comfortably inside this
#   headroom).
#
#   `worker`, per resolved role (each loop group needs at most ONE
#   concurrently-held connection — see the constants below):
#       DB_POOL_SIZE = (WORKER_HOUSEKEEPING_HELD_CONNECTIONS if `housekeeping`)
#                    + (WORKER_SCHEDULER_HELD_CONNECTIONS if `scheduler`)
#                    + (WORKER_ORCHESTRATOR_HELD_CONNECTIONS if `orchestrator`)
#                    + POOL_HEADROOM
#
# See DEPLOYMENT.md's "Scheduler pool sizing" section for the
# operator-facing version of this rule.
WORKER_HOUSEKEEPING_HELD_CONNECTIONS = 1  # the leader lock's own held connection
WORKER_SCHEDULER_HELD_CONNECTIONS = 1  # the claim batch's own held connection (sequential, not N)

# ---------------------------------------------------------------------------
# Execution environments (schema and admin CRUD only)
# ---------------------------------------------------------------------------
# An environment is an `mcp_servers` row (kind='environment') plus its
# `execution_environments` sidecar and `environment_tools` (migration 0130).
# Every bound below is ALSO a CHECK constraint (the migration freezes the
# values as literals; `backend/db/models/environments.py` builds its CHECKs
# from these), and the service (`backend/services/execution_environments.py`)
# refuses an out-of-range value with a structured 422 before the database
# sees it. The runtime (the sandbox runner, sessions) is built separately.

# The base image a new environment starts from: the smallest official Debian
# (apt packages are the point, so not Alpine/distroless).
DEFAULT_ENVIRONMENT_BASE_IMAGE = "debian:trixie-slim"
# How long a session may sit unused before the reaper ends it (15 min).
DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS = 900
ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS = 60
ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS = 86400
# The longest a session may live, used or not (2 h). Never below the
# idle timeout (`ck_execution_environments_idle_within_lifetime`).
DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS = 7200
ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS = 300
ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS = 86400
# Concurrent sessions per environment (3); session_start past it is a
# tool error naming the ceiling.
DEFAULT_ENVIRONMENT_MAX_INSTANCES = 3
ENVIRONMENT_MAX_INSTANCES_MIN = 1
ENVIRONMENT_MAX_INSTANCES_MAX = 50
# Helper library (decision 2026-10-21): scripts the model keeps
# for itself, private per user x persona x environment. The admin sets two
# limits per environment, on its edit page. "Helpers per user" counts per
# (user, persona, environment); "Helper size" is one helper's content in bytes.
DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT = 20
ENVIRONMENT_HELPER_MAX_COUNT_MIN = 1
ENVIRONMENT_HELPER_MAX_COUNT_MAX = 100
DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES = 64 * 1024
ENVIRONMENT_HELPER_MAX_BYTES_MIN = 1024
ENVIRONMENT_HELPER_MAX_BYTES_MAX = 256 * 1024
# The helper listing appended to a tool description is capped on its own (an
# admin may allow up to ENVIRONMENT_HELPER_MAX_COUNT_MAX helpers): lines past it
# collapse into "... and N more helpers in /work/helpers".
ENVIRONMENT_HELPER_LISTING_MAX_CHARS = 8 * 1024
# A helper's name is a plain file name: at most this many characters.
ENVIRONMENT_HELPER_NAME_MAX_CHARS = 64
# A helper's one-line description: at most this many characters.
ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS = 200
# Where a session's helpers live (read-only copies; the saved version is the
# database's).
ENVIRONMENT_HELPERS_DIR = "/work/helpers"
# apt packages per environment.
ENVIRONMENT_MAX_PACKAGES = 200
# Pip and npm packages per environment, each list.
ENVIRONMENT_MAX_PIP_PACKAGES = 200
ENVIRONMENT_MAX_NPM_PACKAGES = 200
# Pinned build-time files per environment, and the rules of one
# file. A file is a download (https only, pinned by its sha256) that the image
# build places read-only, or unpacks when it is an archive. CollHive's own build
# code fetches and unpacks it; no command from a definition ever runs.
ENVIRONMENT_MAX_FILES = 32
ENVIRONMENT_BUILD_FILE_URL_MAX_CHARS = 2048
ENVIRONMENT_BUILD_FILE_PATH_MAX_CHARS = 1024
# The only places a file may be put, and the part of /opt that is CollHive's own.
ENVIRONMENT_BUILD_FILE_ROOTS = ("/opt/", "/usr/local/share/")
ENVIRONMENT_BUILD_FILE_RESERVED_PATH = "/opt/collhive"
# One download, enforced while it streams; and all of one environment's files.
ENVIRONMENT_BUILD_FILE_MAX_BYTES = 2 * 1024**3
ENVIRONMENT_BUILD_FILES_MAX_TOTAL_BYTES = 8 * 1024**3
# One archive's unpacked size and member count: an archive bomb fails the build.
ENVIRONMENT_BUILD_FILE_MAX_UNPACKED_BYTES = 4 * 1024**3
ENVIRONMENT_BUILD_FILE_MAX_MEMBERS = 100_000
# The unpacked bytes of all of one environment's archives together, enforced while extracting.
ENVIRONMENT_BUILD_FILES_MAX_UNPACKED_TOTAL_BYTES = 8 * 1024**3
# A download that stalls this long between two reads fails; redirects followed.
ENVIRONMENT_BUILD_FILE_READ_TIMEOUT_SECONDS = 60
ENVIRONMENT_BUILD_FILE_MAX_REDIRECTS = 5
# The image of the build's first stage, which fetches and unpacks the files
# (never part of the final image). Pinned by digest, the multi-arch index of
# python:3.13-slim: the Python standard library is all CollHive's script needs.
ENVIRONMENT_BUILD_FILES_FETCH_IMAGE = (
    "python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90"
)
# The "what is installed" text appended to the exec tool's description: the packages past it
# collapse into "... and N more".
ENVIRONMENT_RUNTIME_LISTING_MAX_CHARS = 2 * 1024
# The most installed packages (requested and their dependencies) one build
# records, so a pip freeze of a huge tree cannot grow a row without bound.
ENVIRONMENT_INSTALLED_MAX_ENTRIES = 1000
# Admin-declared tools per environment (the built-ins do not count).
ENVIRONMENT_MAX_TOOLS = 50
# argv tokens per declared tool's template.
ENVIRONMENT_ARGV_MAX_TOKENS = 64
# A declared tool's run timeout (it bounds `docker exec`).
DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS = 60
ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS = 1
ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS = 3600
# What a call to an environment tool returns until the runtime ships:
# `backend/agents/groups/base.py::_dispatch_tool_call` refuses it with this
# tool error, never dispatching and never ending the turn.
ENVIRONMENTS_UNAVAILABLE_MESSAGE = (
    "Execution environments are not available yet: this tool cannot run. "
    "Tell the user the environment could not be used and continue without it."
)

# ---------------------------------------------------------------------------
# The sandbox runner (topology decision 2026-10-12)
# ---------------------------------------------------------------------------
# A separate process role (`PROCESS_ROLE=sandbox-runner`, `python -m
# backend.sandbox_runner`): the ONLY holder of the Docker socket and the only
# importer of aiodocker, with no database access. It serves a small CollHive
# API (never the Docker API) that the backend and the worker call directly —
# the one hop. See `backend/sandbox_runner/`.

# host:port the runner's API listens on. On the same host: the dedicated
# internal compose network only, never published, no Caddy route.
ENV_SANDBOX_RUNNER_BIND = "SANDBOX_RUNNER_BIND"
DEFAULT_SANDBOX_RUNNER_BIND = "0.0.0.0:8100"

# The shared secret every runner route requires as `Authorization: Bearer
# <token>`, compared in constant time. The runner, and any backend that will
# call one (SANDBOX_RUNNER_URL set, or the in-process dev runner below),
# refuse to boot without it in production and refuse this dev default there
# (like WEB_SESSION_SIGNING_KEY). Outside production an unset token falls
# back to this default, so `make dev` needs no extra setting.
ENV_SANDBOX_RUNNER_TOKEN = "SANDBOX_RUNNER_TOKEN"
DEFAULT_SANDBOX_RUNNER_TOKEN = "dev-sandbox-runner-token-change-in-prod"

# Where the backend reaches the runner, e.g. `http://sandbox-runner:8100`.
# Unset: environments report "sandbox runner not configured" (never a
# crash), unless the in-process dev runner below runs, in which case the
# backend calls it on loopback. No default.
ENV_SANDBOX_RUNNER_URL = "SANDBOX_RUNNER_URL"

# The `ENVIRONMENT` values that count as development (unset included): the
# only ones where the runner's dev token default and the in-process dev runner
# are accepted. Anything else — production, staging, a typo — is not dev.
# (The repo's older guards refuse only `production`/`prod`; the runner's
# token is public in this repository, so it fails closed instead.)
SANDBOX_RUNNER_DEV_ENVIRONMENTS: tuple[str, ...] = ("", "development", "dev", "test")

# Plain `http://` is allowed only to these hosts: the runner's compose service
# name on the dedicated internal network, and loopback (the in-process dev
# runner). Any other host is a remote runner and needs `https://` — a boot
# refusal otherwise. A host-name rule rather than an address check: it is
# decided from the URL alone, at boot, with no DNS lookup to race.
SANDBOX_RUNNER_INTERNAL_HOSTS: tuple[str, ...] = ("sandbox-runner", "localhost", "127.0.0.1", "::1")

# TLS for a remote runner. On the runner: the certificate chain and key it
# serves (both or neither). On the caller: an optional CA bundle to verify
# the runner against (unset: the system trust store).
ENV_SANDBOX_RUNNER_TLS_CERT = "SANDBOX_RUNNER_TLS_CERT"
ENV_SANDBOX_RUNNER_TLS_KEY = "SANDBOX_RUNNER_TLS_KEY"
ENV_SANDBOX_RUNNER_TLS_CA = "SANDBOX_RUNNER_TLS_CA"

# `all` mode only (`make dev`): also serve the runner's API in-process — on
# 127.0.0.1 only, at SANDBOX_RUNNER_BIND's port — when this is true and Docker
# is reachable. Off by default, so a laptop without Docker starts exactly as
# before. Refused outside development (SANDBOX_RUNNER_DEV_ENVIRONMENTS): there
# the runner must be its own service, the only one holding the Docker socket.
# Ignored by every other role.
ENV_ENVIRONMENTS_ENABLED = "ENVIRONMENTS_ENABLED"
DEFAULT_ENVIRONMENTS_ENABLED = False

# The backend client's per-call timeouts (`backend/sandbox_runner/client.py`).
# Not env-tunable: the session-start and per-tool exec bounds are separate.
SANDBOX_RUNNER_CONNECT_TIMEOUT_SECONDS = 5.0
SANDBOX_RUNNER_HEALTH_TIMEOUT_SECONDS = 5.0

# What an environment reports when no runner is configured.
SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE = (
    "No sandbox runner is configured on this deployment (an administrator adds one under "
    "System, Sandbox runners)."
)

# The platform version a freshly created `system_config` row carries (the boot seed, and the first
# row a sandbox-runner seed flag has to create when none exists yet).
DEFAULT_PLATFORM_VERSION = "0.1.0"

# Several runners. The registry (`backend/services/sandbox_runners.py`):
# at most this many, a name and an address of bounded size, a token like a definition source's,
# a CA bundle of bounded size, and one short sentence for the last failed check.
SANDBOX_RUNNERS_MAX = 20
SANDBOX_RUNNER_NAME_MAX_LENGTH = 100
SANDBOX_RUNNER_URL_MAX_LENGTH = 2048
SANDBOX_RUNNER_TOKEN_MAX_BYTES = 4096
SANDBOX_RUNNER_TLS_CA_MAX_BYTES = 65536
SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS = 500
# The housekeeping loop checks every runner's health route this often (not env-tunable).
SANDBOX_RUNNER_CHECK_SECONDS = 60
# How many records an in-use refusal names.
SANDBOX_RUNNER_IN_USE_NAMED_MAX = 10
# The advisory lock the boot seed of the Default runner takes (several replicas boot together).
SANDBOX_RUNNERS_SEED_LOCK_KEY = 1008_000_000_185
# The name the implicit dev runner (the in-process one, with no row) is listed under.
SANDBOX_RUNNER_IMPLICIT_NAME = "Development (in-process)"

# --- Sandboxes (backend/sandbox_runner/docker_backend.py) ---
# Where the sandbox runner reaches Docker. Unset: aiodocker's own discovery
# (the Docker context, then the local socket — the compose service mounts
# /var/run/docker.sock). The runner is the ONLY process that may reach Docker
# (topology decision 2026-10-12).
ENV_DOCKER_HOST = "DOCKER_HOST"
# Which runner owns a sandbox: several runners can share one
# Docker daemon (a dev in-process runner beside a compose one, two stacks), and
# each must act - adopt, sweep, reach - only on its own sandboxes. Read only by
# the sandbox runner; a short slug.
ENV_SANDBOX_RUNNER_ID = "SANDBOX_RUNNER_ID"
DEFAULT_SANDBOX_RUNNER_ID = "default"
SANDBOX_RUNNER_ID_PATTERN = r"[a-z0-9][a-z0-9-]{0,62}"
# On every sandbox and sandbox network the runner creates. One WITHOUT the
# label (made before runners had ids) belongs to the runner whose id is
# DEFAULT_SANDBOX_RUNNER_ID, so an upgrade keeps sweeping its old sandboxes.
ENVIRONMENT_LABEL_RUNNER_ID = "collhive.runner_id"
# A runner whose id changed (or was mistyped) no longer owns what it made: it
# says so at startup and then at most this often, while the max-lifetime rule
# (any runner removes a foreign sandbox past its label deadline) cleans up.
SANDBOX_RUNNER_FOREIGN_WARN_INTERVAL_SECONDS = 3600.0

# The OCI runtime every session container runs under: `runc`
# (Docker's default) or `runsc` (gVisor — recommended where the host can
# install it). A closed set: anything else refuses to boot the runner.
ENV_ENVIRONMENT_RUNTIME = "ENVIRONMENT_RUNTIME"
DEFAULT_ENVIRONMENT_RUNTIME = "runc"
ENVIRONMENT_RUNTIMES: tuple[str, ...] = ("runc", "runsc")

# The most stdout+stderr one command may produce. Counted WHILE reading:
# the command is killed at the cap (unlike the CLI wrapper's after-the-fact
# check) and the caller gets the beginning of each stream.
ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES = "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES"
DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES = 1024 * 1024
ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX = 64 * 1024 * 1024
# The floor: pydantic-ai's shell directory listing pages 64 KiB (~88 KB of
# base64) per command through this cap. (File reads use their own 1 MiB
# chunks under a separate cap; writes stream stdin and produce no output.)
ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MIN = 128 * 1024

# Hardening every session container is created with (one function builds
# the create body: docker_backend.build_container_create_body). Not
# env-tunable: per-environment limits are a later decision.
# The non-root identity commands run as: `nobody:nogroup`, present in the
# Debian base image and owning nothing on the host.
ENVIRONMENT_CONTAINER_UID = 65534
ENVIRONMENT_CONTAINER_GID = 65534
# One CPU, 2 GiB of memory (the tmpfs mounts below count against it), no
# swap, 256 processes.
ENVIRONMENT_CONTAINER_NANO_CPUS = 1_000_000_000
ENVIRONMENT_CONTAINER_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
ENVIRONMENT_CONTAINER_PIDS_LIMIT = 256
# The root filesystem is read-only; `/work` (the working directory, owned by
# the session user) and `/tmp` are size-bounded tmpfs mounts that vanish
# with the container, so no state outlives a session.
ENVIRONMENT_WORK_DIR = "/work"
ENVIRONMENT_WORK_TMPFS_BYTES = 1024 * 1024 * 1024
ENVIRONMENT_TMP_TMPFS_BYTES = 256 * 1024 * 1024
# The sandbox size per runner (migration 0187). A runner has a default and
# a maximum for CPUs, memory and the `/work` space; today's sizes above are the defaults
# (1 CPU, 2048 MiB, 1024 MiB of `/work`). The absolute bounds are also CHECK constraints and the
# only limits the runner itself enforces: the maximum is CollHive's policy, not a host-side guard.
DEFAULT_SANDBOX_CPUS = 1
DEFAULT_SANDBOX_MEMORY_MIB = 2048
DEFAULT_SANDBOX_WORK_MIB = 1024
SANDBOX_CPUS_MIN = 1
SANDBOX_CPUS_MAX = 64
SANDBOX_MEMORY_MIB_MIN = 1024
SANDBOX_MEMORY_MIB_MAX = 262144
SANDBOX_WORK_MIB_MIN = 256
SANDBOX_WORK_MIB_MAX = 65536
# `/work` and `/tmp` are memory-backed: `work_mib + SANDBOX_TMP_MIB` must leave at least
# `SANDBOX_PROGRAM_MEMORY_FLOOR_MIB` of the memory for programs. Today's own size
# (`DEFAULT_SANDBOX_MEMORY_MIB` with `DEFAULT_SANDBOX_WORK_MIB`) meets it exactly.
SANDBOX_TMP_MIB = ENVIRONMENT_TMP_TMPFS_BYTES // (1024 * 1024)
SANDBOX_PROGRAM_MEMORY_FLOOR_MIB = 768
# GPU sandboxes (migration 0188). Read only by the sandbox runner: which GPUs it
# offers its sandboxes. `none` (default), `all` (every GPU it finds), or a comma list of
# `nvidia:<index or UUID>` / `amd:renderD<N>` / `intel:renderD<N>`;
# each is checked at boot with a probe container. `all` never includes Intel: an
# Intel GPU is offered only when listed.
ENV_SANDBOX_RUNNER_GPUS = "SANDBOX_RUNNER_GPUS"
DEFAULT_SANDBOX_RUNNER_GPUS = "none"
# A sandbox's GPU is a label (the runner rebuilds who holds which GPU from Docker after a
# restart and keeps no state of its own): the GPU's id, as the runner reports it.
ENVIRONMENT_LABEL_GPU = "collhive.gpu"
# On every GPU probe container (with `collhive.runner_id`): a runner removes its leftovers at boot.
ENVIRONMENT_LABEL_GPU_PROBE = "collhive.gpu_probe"
# What NVIDIA's toolkit mounts for a sandbox: compute (CUDA), utility (nvidia-smi) and graphics
# (OptiX/Vulkan renderers).
NVIDIA_GPU_CAPABILITIES: tuple[str, ...] = ("gpu", "compute", "utility", "graphics")


class GpuVendor(StrEnum):
    """A GPU vendor a runner can hand to a sandbox."""

    NVIDIA = "nvidia"
    AMD = "amd"
    INTEL = "intel"


GPU_VENDOR_LABELS = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}


class EnvironmentGpu(StrEnum):
    """``execution_environments.gpu`` (migration 0188), and the runner request's
    ``gpu``: ``none`` (the default), ``any`` (whichever GPU is free) or one vendor."""

    NONE = "none"
    ANY = "any"
    NVIDIA = "nvidia"
    AMD = "amd"
    INTEL = "intel"


AMD_KFD_DEVICE = "/dev/kfd"
AMD_RENDER_DIR = "/dev/dri"
# The short probe containers that check a GPU at boot, and what they run in: bounded in time,
# no network, torn down after.
GPU_PROBE_TIMEOUT_SECONDS = 60.0
GPU_PROBE_IMAGE_PULL_SECONDS = 300.0
GPU_PROBE_OUTPUT_MAX_BYTES = 64 * 1024
# The most a runner reports or hands out (one GPU per sandbox, a host holds a handful).
SANDBOX_RUNNER_GPUS_MAX = 32
# The labels every sandbox carries: what it is (the worker's reconciliation
# lists sandboxes by them) and its lease (below).
ENVIRONMENT_LABEL_MANAGED = "collhive.managed"
ENVIRONMENT_LABEL_ENVIRONMENT_ID = "collhive.environment_id"
ENVIRONMENT_LABEL_SESSION_ID = "collhive.session_id"
ENVIRONMENT_LABEL_DEFINITION_HASH = "collhive.definition_hash"
ENVIRONMENT_LABEL_IDLE_TTL = "collhive.idle_ttl"
ENVIRONMENT_LABEL_MAX_LIFETIME = "collhive.max_lifetime"
ENVIRONMENT_LABEL_CREATED_AT = "collhive.created_at"
# `exec` timing: how often a running command's state is polled (backing off
# from the first interval to the steady one), how long
# its output is still read after it exits (a background child may hold the
# pipe open), and how long killing a command may take.
ENVIRONMENT_EXEC_FIRST_POLL_SECONDS = 0.005
ENVIRONMENT_EXEC_POLL_INTERVAL_SECONDS = 1.0
ENVIRONMENT_EXEC_DRAIN_GRACE_SECONDS = 1.0
ENVIRONMENT_EXEC_KILL_TIMEOUT_SECONDS = 5.0
# How long a SIGKILLed command's sandbox is re-checked before the kill counts
# as a normal result: a `docker rm -f` can still show the container running
# for a moment after the command dies.
ENVIRONMENT_EXEC_GONE_RECHECK_SECONDS = 1.0
# How long the runner waits for Docker to answer a reachability ping.
DOCKER_PING_TIMEOUT_SECONDS = 3.0

# The lease (the runner's own safety net, whatever the callers do): a sandbox
# carries its `idle_ttl` and `max_lifetime` (seconds, within the
# ENVIRONMENT_IDLE_TIMEOUT_* / ENVIRONMENT_MAX_LIFETIME_* bounds above) and its
# creation time as labels. Every exec, file operation and heartbeat renews the
# idle window; a sweep at startup and every SANDBOX_LEASE_SWEEP_INTERVAL_SECONDS
# removes a sandbox idle past its ttl or older than its max lifetime,
# whatever the heartbeats say.
SANDBOX_LEASE_SWEEP_INTERVAL_SECONDS = 60.0

# Sandbox images: `collhive-env/<environment_id>:<definition_hash>` (built by the
# image build). The sweep also removes a `collhive-env` image that no container uses
# once it has gone unused this long.
ENVIRONMENT_IMAGE_REPOSITORY = "collhive-env"
ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS = 7

# The largest file one read or write through the runner's API may move. A
# read is bounded while it reads (chunk by chunk, aborting past this size),
# never by a size checked beforehand.
ENVIRONMENT_FILE_MAX_BYTES = 32 * 1024 * 1024
# The longest one file operation through the runner's API may take.
ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS = 60.0

# /dev/shm for every sandbox: Docker's 64 MiB default is too small for
# Chromium (headless browsing is a target use case); it counts against the
# memory limit like the tmpfs mounts.
ENVIRONMENT_CONTAINER_SHM_BYTES = 256 * 1024 * 1024

# The sweep leaves a sandbox younger than this alone when it is not (yet)
# running: a create in progress is `created` until its start returns.
SANDBOX_CREATE_GRACE_SECONDS = 120

# The largest request body the runner reads: a file upload (the file cap plus
# headroom), and anything else (exec argv, create). Enforced while the body
# streams in, before it is parsed — chunked uploads included.
SANDBOX_RUNNER_MAX_UPLOAD_BYTES = ENVIRONMENT_FILE_MAX_BYTES + 64 * 1024
SANDBOX_RUNNER_MAX_JSON_BYTES = 4 * 1024 * 1024

# --- Files in and out of sandboxes (decisions 2026-10-14) -------
# The largest sandbox-only attachment an employee may send (any media type
# outside the model-readable sets), and so the largest file one message
# carries into /work/in. The count limit stays MAX_IMAGES_PER_MESSAGE (5).
ENVIRONMENT_ATTACHMENT_MAX_BYTES = 32 * 1024 * 1024
# What one chat turn (or one automation run step) may deliver OUT of the
# sandboxes: at most this many files, each at most ENVIRONMENT_FILE_MAX_BYTES,
# and this many bytes in total. Anything over is skipped and the tool result's
# `note` says so.
ENVIRONMENT_OUTPUT_MAX_FILES = 10
ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
# The directories of the file convention inside a sandbox: attachments are
# copied into IN_DIR; files written to OUT_DIR are delivered with the answer
# and then moved to DELIVERED_DIR (a subdirectory of OUT_DIR, never listed
# as a deliverable itself: the listing is of regular files directly in OUT_DIR).
ENVIRONMENT_IN_DIR = "/work/in"
ENVIRONMENT_OUT_DIR = "/work/out"
ENVIRONMENT_DELIVERED_DIR = "/work/out/.delivered"
# The runner's directory listing returns at most this many regular files
# (`truncated` says so).
SANDBOX_FILE_LIST_MAX_ENTRIES = 200
# The sandbox View page's live parts. The runner's Docker stats
# read (one sample, no streaming) and its in-sandbox reads (the workspace's
# disk use, the process list) are each bounded by these; the processes route
# returns at most SANDBOX_PROCESS_LIST_MAX_ENTRIES (`truncated` says so).
SANDBOX_STATS_TIMEOUT_SECONDS = 5.0
SANDBOX_INSPECT_TIMEOUT_SECONDS = 10.0
SANDBOX_PROCESS_LIST_MAX_ENTRIES = 100
# What the process list shows for a process whose program is not one of the
# image's system programs (its exe lies in /work or /tmp, or anywhere else a
# user can write): never a name that could come from a user file.
SANDBOX_WORKSPACE_PROGRAM_LABEL = "workspace program"
# The admin backend's wait on those two routes: both bounds plus a margin.
SANDBOX_RUNNER_INSPECT_TIMEOUT_SECONDS = (
    SANDBOX_STATS_TIMEOUT_SECONDS + SANDBOX_INSPECT_TIMEOUT_SECONDS + 5.0
)
# A copied-in file's name (after sanitising) is at most this many UTF-8 BYTES
# (a filesystem's NAME_MAX counts bytes: 200 CJK characters would be 600).
ENVIRONMENT_FILENAME_MAX_BYTES = 200
# The marker offers the model the tokens of this many EARLIER attachments of
# the conversation (newest first) for import_attachment.
ENVIRONMENT_EARLIER_ATTACHMENTS_LISTED = 20
# Headers of the attachment download route: the sandboxing
# CSP and the nosniff header go on every download.
ATTACHMENT_DOWNLOAD_CSP = "sandbox; default-src 'none'"
# The media types the download route serves under their own name; every other
# type is served as application/octet-stream (an allowlist: case variants,
# parameters and unknown or active types all fall to the opaque type).
ATTACHMENT_DOWNLOAD_SAFE_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "application/pdf",
        "text/plain",
        "text/csv",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
    }
)

# Pending uploads (the HTTP upload route): a file sent to
# `POST /api/conversations/.../attachments` waits, owned by its sender, for a
# chat frame's `attachment_ids` to bind it to a message. One not bound within
# this long is deleted with its blob by the daily conversation reaper (so it
# lives between this long and a day more); one user holds at most this many.
PENDING_UPLOAD_TTL_SECONDS = 24 * 60 * 60
# A file a turn delivered before it PAUSED waits the same way (a
# pending `sandbox_output` row, no message yet) until the attempt that writes
# the reply adopts it. The pending reaper never deletes one while its
# conversation has a paused, queued or running turn (a desktop or soft-limit
# pause has no expiry); once nothing can adopt it any more (the checkpoint was
# discarded by a new prompt or a Retry) it is deleted this long after it was stored.
PENDING_DELIVERED_FILE_TTL_SECONDS = 3 * 24 * 60 * 60
MAX_PENDING_UPLOADS_PER_USER = 20
# How many uploads one user may have in flight at once (each is buffered in
# memory up to 32 MiB while it is read): more get 429 at once.
MAX_CONCURRENT_UPLOADS_PER_USER = 3
# Headers of the upload route: the file name travels percent-encoded.
UPLOAD_FILENAME_HEADER = "X-CollHive-Filename"
# A media type is `type/subtype` (RFC 6838 restricted names), nothing else.
MEDIA_TYPE_PATTERN = r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}"

# ---------------------------------------------------------------------------
# Egress for internet-enabled sandboxes (decisions 2026-10-13 and 2026-10-14)
# ---------------------------------------------------------------------------
# A sandbox whose environment has `internet_access` joins an INTERNAL Docker
# network of its own whose only other member is CollHive's egress proxy
# (`PROCESS_ROLE=egress-proxy`, `python -m backend.egress_proxy`, same image).
# The proxy is the sandbox's only way out: it serves HTTP CONNECT and
# absolute-form plain HTTP, and connects only to PUBLIC addresses
# (`ipaddress.is_global`), only on EGRESS_PROXY_ALLOWED_PORTS, to exactly the
# address it checked. A sandbox without internet access keeps
# `NetworkMode: none`. See `backend/egress_proxy/` and
# `backend/sandbox_runner/egress.py`.

# host:port the proxy listens on (every interface: it is reachable only on
# the per-sandbox internal networks it is connected to, plus its own
# `egress` network, and never published). The runner reads the port too, to
# point each sandbox's HTTP(S)_PROXY at it.
ENV_EGRESS_PROXY_BIND = "EGRESS_PROXY_BIND"
DEFAULT_EGRESS_PROXY_BIND = "0.0.0.0:3128"

# The only destination ports the proxy connects to (CONNECT and plain HTTP).
EGRESS_PROXY_ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})

# Bounds. The request head (request line plus headers) is read within the
# header timeout and may not exceed the header size; a destination must
# resolve and accept the connection within the resolve and connect
# timeouts; a tunnel or forwarded request closes after the idle timeout with
# no byte in either direction, and after the maximum duration whatever it
# does. Connections beyond the global cap, or beyond the cap for one source
# address (one sandbox: each has its own network and address), are refused.
EGRESS_PROXY_MAX_HEADER_BYTES = 16 * 1024
EGRESS_PROXY_MAX_HEADER_LINES = 100
EGRESS_PROXY_HEADER_TIMEOUT_SECONDS = 10.0
EGRESS_PROXY_RESOLVE_TIMEOUT_SECONDS = 10.0
EGRESS_PROXY_CONNECT_TIMEOUT_SECONDS = 10.0
EGRESS_PROXY_IDLE_TIMEOUT_SECONDS = 300.0
EGRESS_PROXY_MAX_TUNNEL_SECONDS = 3600.0
# 128 sandboxes each at their own cap fill the global cap (2048 / 16), so a
# handful of busy sandboxes can never starve the rest (at 512 / 64,
# eight could).
EGRESS_PROXY_MAX_CONNECTIONS = 2048
EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE = 16
# The connection log is bounded (one sandbox looping on refused
# CONNECTs wrote ~1,600 lines/s). Per window, each source address gets at
# most EGRESS_PROXY_LOG_LINES_PER_SOURCE one-line-per-connection records and
# all sources together at most EGRESS_PROXY_LOG_LINES_TOTAL; past either,
# connections are only counted, by decision, and each source with counted
# connections gets ONE summary line when the window closes. Over-cap
# refusals (429/503) are never logged one by one, only counted.
EGRESS_PROXY_LOG_WINDOW_SECONDS = 60.0
EGRESS_PROXY_LOG_LINES_PER_SOURCE = 20
EGRESS_PROXY_LOG_LINES_TOTAL = 600
# How much one read of a tunnel moves at a time.
EGRESS_PROXY_READ_CHUNK_BYTES = 64 * 1024
# After a refusal the proxy reads (and drops) what the client already sent
# for at most this long before closing: closing with unread data resets the
# connection, which can destroy the refusal before the client reads it.
EGRESS_PROXY_REFUSAL_LINGER_SECONDS = 1.0

# The name sandboxes reach the proxy by: its network alias on every
# per-sandbox network (HTTP_PROXY=http://egress-proxy:<port>).
EGRESS_PROXY_ALIAS = "egress-proxy"

# Internet access needs at least this Docker Engine: before
# 26.0.0 a container on an internal network could still resolve external
# names through Docker's embedded DNS — a way out past the proxy
# (CVE-2024-29018). The runner reads the daemon's version once and refuses
# an internet-enabled start below it.
EGRESS_MIN_DOCKER_ENGINE_VERSION: tuple[int, int, int] = (26, 0, 0)

# The label the proxy container carries (set in docker-compose.prod.yml).
# The runner connects a container to sandbox networks only when it is named
# EGRESS_PROXY_CONTAINER below, running, AND carries this label, so a typo'd
# name can never attach some other container to every sandbox.
EGRESS_PROXY_CONTAINER_LABEL = "collhive.egress_proxy"

# On the sandbox runner: the egress proxy's container name. Unset (`make
# dev`'s in-process runner, or an install without the proxy) means no proxy:
# a sandbox start with internet access is REFUSED, never given an open
# network. docker-compose.prod.yml sets it to the proxy service's fixed
# container_name.
ENV_EGRESS_PROXY_CONTAINER = "EGRESS_PROXY_CONTAINER"

# On the sandbox runner: the private IPv4 range per-sandbox networks are
# carved from, one /ENVIRONMENT_SANDBOX_NETWORK_PREFIX each, allocated by
# reading the existing Docker networks (never Docker's default address
# pools, which run out after a few dozen networks). Must be non-global
# (private) space: the proxy joins every sandbox network, so a sandbox subnet
# in public space would shadow those public addresses for the proxy. A /16
# holds 8192 sandbox networks.
ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL = "ENVIRONMENT_SANDBOX_NETWORK_POOL"
DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL = "10.213.0.0/16"
# A /29: 8 addresses, of which the sandbox and the proxy use two.
ENVIRONMENT_SANDBOX_NETWORK_PREFIX = 29

# Per-sandbox egress rules (decision 2026-10-29). The
# runner writes each sandbox network's rule into ONE JSON file on a volume
# (`docker-compose.prod.yml`: `egress_rules`, read-write on the runner,
# read-only on the proxy); the proxy re-reads it when it changes. A fixed
# path, deliberately not an env var: both containers mount the volume
# here. See `backend/egress_proxy/rules_file.py`.
EGRESS_RULES_FILE = "/run/collhive-egress/rules.json"
EGRESS_RULES_FILE_VERSION = 1
# The most entries one allowlist rule may carry, and the longest entry.
EGRESS_RULE_MAX_ENTRIES = 64
EGRESS_RULE_ENTRY_MAX_LENGTH = 270
# What the egress proxy reports back about the destinations it refused, for the rules that carry
# a `report_key` (a workspace with a site allowlist): ONE JSON file on its own volume
# (`docker-compose.prod.yml`: `egress_reports`, read-write on the proxy, read-only on the sandbox
# runner, which serves it at `GET /egress/refusals`). A fixed path, deliberately not an env var.
# See `backend/egress_proxy/refusal_report.py`.
EGRESS_REPORTS_FILE = "/run/collhive-egress-reports/refusals.json"
EGRESS_REPORTS_FILE_VERSION = 1
# The most hosts counted per report key (the oldest `last_seen` is dropped past it), the most keys
# (the key with the oldest activity is dropped), the file's hard size cap (the oldest hosts go
# first) and how often a changed report is written.
EGRESS_REPORT_MAX_HOSTS = 200
EGRESS_REPORT_MAX_KEYS = 64
EGRESS_REPORTS_FILE_MAX_BYTES = 2 * 1024 * 1024
EGRESS_REPORT_FLUSH_SECONDS = 10.0
# The backend's side: how often the housekeeping pass reads every runner's report, the most hosts
# kept per workspace and how long a host stays without being seen again.
ENVIRONMENT_EGRESS_REFUSALS_POLL_SECONDS = 60
ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS = 200
ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS = 30
# What the Studio Assistant's environment read tool lists.
ENVIRONMENT_EGRESS_REFUSALS_ASSISTANT_TOP = 20
# The sandbox runner's own reading of the file: it serves at most this much.
EGRESS_REPORTS_READ_MAX_BYTES = EGRESS_REPORTS_FILE_MAX_BYTES
# The Docker network label holding a sandbox network's rule (compact JSON):
# what the runner rebuilds the rules file from after a restart.
ENVIRONMENT_LABEL_EGRESS_RULE = "collhive.egress_rule"

# Labels of a per-sandbox network, and the container label naming its
# network's key (the network's name is `collhive-sandbox-<key>`; the container
# id does not exist yet when the network is created, so this key links them).
ENVIRONMENT_LABEL_SANDBOX_NETWORK = "collhive.sandbox_network"
ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX = "collhive-sandbox-"

# ---------------------------------------------------------------------------
# Environment images and tests
# ---------------------------------------------------------------------------
# An environment's image is `collhive-env/<environment_id>:<image_hash>`, where
# the hash covers the base image and the SORTED packages only — never the
# tools (`backend/environments/image.py`), so editing a tool never rebuilds.
# Builds and tests are jobs in Postgres (`environment_builds`,
# `environment_tests`), run by the `orchestrator` loop
# (`backend/orchestrator.py`; `WORKER_ROLES=orchestrator`, in-process in
# `all`), which drives the sandbox runner.

# Labels on every built image (besides ENVIRONMENT_LABEL_MANAGED and
# ENVIRONMENT_LABEL_ENVIRONMENT_ID above).
ENVIRONMENT_LABEL_IMAGE_HASH = "collhive.image_hash"
# The label on the last image of the pinned-files fetch stage, valued with the
# build's random token. The stage's image holds the downloads and stays on the daemon as an
# untagged image once the build ends; the runner removes the ones of its own build by this label.
ENVIRONMENT_LABEL_FILES_STAGE = "collhive.files_stage"
# A fetch-stage image older than this is one a crashed runner left behind: the sweep removes it.
ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS = 3600

# The longest one image build may take, inside the runner (pull + apt). The
# runner's build endpoint is synchronous; the caller waits this long plus
# SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS for its answer.
ENVIRONMENT_BUILD_TIMEOUT_SECONDS = 1800
SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS = 60
# The build log the runner returns and `environment_builds.log_tail` keeps:
# the LAST this many bytes (the end of a log is where apt's error is).
ENVIRONMENT_BUILD_LOG_TAIL_BYTES = 64 * 1024
# The Docker network a build's RUN steps use (apt needs the network): the
# daemon's default build network. Sandboxes themselves always run with
# NetworkMode none (docker_backend.build_container_create_body).
ENVIRONMENT_BUILD_NETWORK_MODE = "default"
# The bound on cleaning up after a stopped build (its step container, a tag
# it still produced).
ENVIRONMENT_BUILD_ABORT_CLEANUP_SECONDS = 30.0

# Per-call timeouts of the other runner calls the orchestrator makes.
SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS = 60.0
SANDBOX_RUNNER_EXEC_MARGIN_SECONDS = 15.0
# Deleting an environment asks the runner, after the delete commits, to
# remove the environment's images. Best effort: the delete
# waits at most this long for the answer, then logs and returns; the
# runner's unused-image prune (ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS) is the
# backstop.
ENVIRONMENT_DELETE_IMAGE_CLEANUP_TIMEOUT_SECONDS = 10.0

# The orchestrator loop: how long it sleeps when no job is queued, how often
# a running job's heartbeat is stamped, and when a running job whose
# heartbeat stopped counts as abandoned (its worker died) and is failed.
ORCHESTRATOR_POLL_INTERVAL_SECONDS = 5.0
ORCHESTRATOR_HEARTBEAT_INTERVAL_SECONDS = 30.0
ORCHESTRATOR_JOB_STALE_SECONDS = 180
# A test run whose image is being built by another orchestrator waits for
# that build, polling this often (the stale rule ends the wait if that
# orchestrator dies).
ORCHESTRATOR_BUILD_WAIT_POLL_SECONDS = 5.0
# How often the orchestrator asks the runner which environment images exist
# and marks ready builds whose image is gone (the runner's unused-image prune).
ORCHESTRATOR_IMAGE_RECONCILE_INTERVAL_SECONDS = 3600.0
# A `worker` running the orchestrator holds up to three connections at once:
# during a test run's inline build, the test's heartbeat, the build's
# heartbeat and the job's own call can overlap (each is brief, none is held
# across a runner call).
WORKER_ORCHESTRATOR_HELD_CONNECTIONS = 3

# Finished jobs kept per environment (newest first). A succeeded build whose
# image has not been removed yet is always kept: it names an image to clean up.
ENVIRONMENT_BUILDS_KEPT = 10
ENVIRONMENT_TESTS_KEPT = 10

# --- services ------------------------------------------------
#
# A service is an admin-written tool function (Python or Node.js) that runs as
# the employee in a sandbox: an `mcp_servers` row (kind='service') plus a
# `services` sidecar. Every bound is enforced by the service layer (a
# structured 422) and mirrored by a CHECK (migration 0170).
# The single entry file's size limit, in bytes.
SERVICE_SOURCE_MAX_BYTES = 256 * 1024
# How long one call may run (the shim's wall-clock bound), seconds.
DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS = 60
SERVICE_CALL_TIMEOUT_MIN_SECONDS = 1
SERVICE_CALL_TIMEOUT_MAX_SECONDS = 600
# Calls of one service running at once (across all employees). The WIRE range
# stays 1..64 (the migration's CHECK); what a service may actually be set to is
# lower, because every concurrent call gets an equal share of the container's
# memory and a share below SERVICE_CALL_MEMORY_FLOOR_BYTES is refused
# (`service_max_concurrent_calls_allowed()` below). The default is the most the
# floor allows.
DEFAULT_SERVICE_MAX_CONCURRENT_CALLS = 5
SERVICE_MAX_CONCURRENT_CALLS_MIN = 1
SERVICE_MAX_CONCURRENT_CALLS_MAX = 64
# --- per-call limits ---------------------------------------------------------
#
# A service's warm container is shared by up to `max_concurrent_calls` calls,
# each as its own uid. The process count is per call (`SERVICE_CALL_NPROC`);
# these make the memory and the temporary files per call too, with no new
# infrastructure (decisions, 2026-11-02).
#
# - A call runs under `prlimit --data=<share>` (RLIMIT_DATA: private writable
#   memory, the heap and anonymous mappings), NOT `--as`: V8 reserves address
#   space it never commits, so an address-space limit kills a Node process at
#   start. The share is automatic: the memory the container has beyond its
#   two tmpfs mounts, divided by the service's `max_concurrent_calls`.
# - The floor. Measured on the real Python and Node images: a call that
#   reads a 16 MiB file and sends it back needs about 144 MiB (Python) and 248
#   MiB (Node, whose relay and child each hold the base64 document) of data
#   limit; a bare start of either needs under 70. 320 MiB leaves about 30%
#   over the Node figure.
# - A call's temporary files go to a private `TMPDIR=/tmp/call-<uid>` (0700,
#   its own uid), removed with the rest of the uid's files after the call.
#   `RLIMIT_FSIZE` caps each file it writes: twice the largest file the bridge
#   carries (a service may stage a converted copy), a quarter of `/tmp`.
# - The service container's `/tmp` and `/dev/shm` tmpfs are smaller than an
#   environment's (they count against the container's memory, so the share
#   above is computed net of them).
SERVICE_CALL_MEMORY_FLOOR_BYTES = 320 * 1024 * 1024
SERVICE_CALL_FSIZE_BYTES = 32 * 1024 * 1024
SERVICE_TMP_TMPFS_BYTES = 128 * 1024 * 1024
SERVICE_SHM_BYTES = 32 * 1024 * 1024
SERVICE_CALL_TMPDIR_PREFIX = "/tmp/call-"
# A workspace daemon's private temporary directory is `<prefix><uid>-<random>`, new at each start.
WORKSPACE_DAEMON_TMP_PREFIX = "/tmp/daemon-"


DEFAULT_SERVICE_MEMORY_MIB = 2048
SERVICE_MEMORY_MIN_MIB = 1024
SERVICE_MEMORY_MAX_MIB = 16384
# The label carrying a service sandbox's memory limit (MiB); a sandbox without it (made before
# the setting existed) has the default.
ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB = "collhive.service_memory_mib"
_MIB = 1024 * 1024
_SERVICE_TMPFS_MIB = (SERVICE_TMP_TMPFS_BYTES + SERVICE_SHM_BYTES) // _MIB


def service_call_memory_bytes(
    max_concurrent_calls: int, memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB
) -> int:
    """The data limit (RLIMIT_DATA) of each call of a service allowed
    *max_concurrent_calls* at once in a container of *memory_mib*: the memory
    beyond its tmpfs mounts, divided equally."""
    return max(0, memory_mib - _SERVICE_TMPFS_MIB) * _MIB // max(1, max_concurrent_calls)


def service_max_concurrent_calls_allowed(memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB) -> int:
    """The most concurrent calls a service with *memory_mib* may be set to: the
    largest N whose per-call share is still at the floor."""
    return min(
        SERVICE_MAX_CONCURRENT_CALLS_MAX,
        (memory_mib - _SERVICE_TMPFS_MIB) * _MIB // SERVICE_CALL_MEMORY_FLOOR_BYTES,
    )


def service_memory_mib_needed(max_concurrent_calls: int) -> int:
    """The memory that gives each of *max_concurrent_calls* the floor."""
    return _SERVICE_TMPFS_MIB + max_concurrent_calls * SERVICE_CALL_MEMORY_FLOOR_BYTES // _MIB


def service_call_tmpdir(uid: int) -> str:
    return f"{SERVICE_CALL_TMPDIR_PREFIX}{uid}"


# The shim's version, part of a service image's hash: bumping it rebuilds
# every service image. (The shim files' own bytes are hashed too, so an edit
# can't ship unnoticed; bump this for a change in what the shim promises.)
# 2: the shims (backend/service_runtime) are baked into the image. 3: the shims report context
# API 4 and carry the live view (`context.stream_frame` / `stream_text`). 4: the shims report
# context API 5 and carry `context.streaming`, and keep the newest frame in the channel's latest
# slot when its spool is full (`collhive-stream frames` writes one spool file per whole frame).
# 5: the shims report context API 6 and put the entry file's folder at the END of Python's module
# path, so a service can `import` the helper files that sit beside its entry file.
SERVICE_RUNTIME_VERSION = 5
# Finished revisions kept per service (newest first), plus the draft's and the
# published one (employees call the published revision).
SERVICE_REVISIONS_KEPT = 20
# Service secrets: named, per service, write-only, encrypted.
# A name is an upper-case identifier (the code reads context.secrets["NAME"]).
SERVICE_SECRET_NAME_PATTERN = r"[A-Z][A-Z0-9_]{0,63}"
SERVICE_SECRETS_MAX = 50
SERVICE_SECRET_VALUE_MAX_BYTES = 8 * 1024
# Shorter secret values are not scrubbed from output (they would mangle text).
SERVICE_SECRET_SCRUB_MIN_CHARS = 4
# A version diff in an audit row or a response is bounded.
SERVICE_DIFF_MAX_LINES = 400
SERVICE_DIFF_MAX_CHARS = 40000
# Try it: the admin's argument document is bounded; the call
# itself keeps the service's own timeout.
SERVICE_TRY_ARGUMENTS_MAX_BYTES = 64 * 1024
# The warm container's lease: how long it may sit unused, and the
# longest it may live. The ranges are the environments' own; the service's
# settings are checked against them (and idle <= lifetime) by the service layer
# and mirrored by CHECKs (migration 0175).
DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS = 900
SERVICE_IDLE_TIMEOUT_MIN_SECONDS = 60
SERVICE_IDLE_TIMEOUT_MAX_SECONDS = 86400
DEFAULT_SERVICE_MAX_LIFETIME_SECONDS = 7200
SERVICE_MAX_LIFETIME_MIN_SECONDS = 300
SERVICE_MAX_LIFETIME_MAX_SECONDS = 86400

# --- helper files ------------------------------------------------
#
# A workspace or a service may carry helper files (decision 2026-12-27): small UTF-8 text files
# (a shared script, a module, a config) that belong to the definition, live in CollHive, are edited
# in Studio and by the Studio Assistant, and ship with the definition. Text only: a file with a NUL
# byte or invalid UTF-8 is refused by name. The one validator is
# `backend/environments/helper_files.py`; the same numbers are CHECKed in the database (migration
# 0216) as shape and count.
HELPER_FILES_MAX_COUNT = 32
HELPER_FILE_MAX_BYTES = 256 * 1024
HELPER_FILES_MAX_TOTAL_BYTES = 1024 * 1024
# The helper list as JSON (escapes counted) sent to the sandbox runner, kept well under its
# SANDBOX_RUNNER_MAX_JSON_BYTES (4 MiB) so the rest of a request still fits.
HELPER_FILES_MAX_WIRE_BYTES = 3 * 1024 * 1024
HELPER_PATH_MAX_LENGTH = 200
HELPER_PATH_MAX_SEGMENTS = 4
# Where a workspace's helpers sit in its image (root-owned, 0444, or 0555 when executable). Under
# /opt/collhive, which a build-time file may never use, so the two cannot collide.
WORKSPACE_HELPERS_DIR = "/opt/collhive/definition"
# The build-context folder the helpers travel in to the image build.
WORKSPACE_HELPERS_CONTEXT_DIR = "collhive-helpers"
# A definition's helper files sit under this folder of the version folder and of the zip, never at
# its root: `helpers/lib/wrap.py` can never collide with `definition.yaml`, `README.md` or a
# service's entry file, and a root file that is not listed stays an extra file.
DEFINITION_HELPERS_DIR = "helpers"

# --- definitions ------------------------------------------------
#
# A definition is an importable workspace or service: a `definition.yaml`, a
# service's entry file and an optional README, as one zip (or a workspace as a bare
# yaml). Every bound is checked on the bytes actually read, never on the sizes the
# archive declares (`backend/definitions/package.py`).
# The definition format versions this backend reads (`requires.definition_schema`).
# 2 is a workspace that declares a tool with a live view; a service's definition stays at 1 (it
# declares its live view through `requires.context_api`).
# 3 is a workspace with helper files (see DEFINITION_HELPERS_DIR).
# 4 is a workspace with daemons (see "workspace daemons" below).
# 5 is a workspace with a site allowlist (`network_allowlist`).
# 6 is a workspace with a tool that takes a secret input (``x-collhive-secret``).
# 7 is a workspace with `settings` (see "definition settings" below).
DEFINITION_SCHEMA_VERSIONS = (1, 2, 3, 4, 5, 6, 7)
# The first definition format with a workspace tool's `live_view`: an export with a streaming tool
# declares it, so an older CollHive says "needs a newer CollHive" instead of dropping the setting;
# a workspace with a `live_view` tool that requires less is refused at import.
WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA = 2
# The first definition format with helper files: a workspace definition with `helpers` declares at
# least this, and one that requires less is refused at import.
WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA = 3
# The first definition format with daemons: a workspace definition with `daemons` declares at
# least this, so an older CollHive lists it as needing an update; one that requires less is
# refused at import.
WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA = 4
# The first definition format with a secret input on a workspace tool: a tool whose input schema
# carries ``x-collhive-secret`` makes the workspace declare at least this, so an older CollHive says
# "needs a newer CollHive"; one that requires less is refused at import.
WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA = 6
# The first definition format with a workspace's `network_allowlist` (the sites its internet access
# is limited to): a definition with one declares at least this, so an older CollHive lists it as
# needing an update instead of failing on an unknown field; one that requires less is refused.
WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA = 5
# The first definition format with a workspace's `settings`: a workspace that declares some
# declares at least this, so an older CollHive says "needs a newer CollHive"; one that requires
# less is refused at import. A service needs context API SERVICE_SETTINGS_MIN_CONTEXT_API.
WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA = 7
# The definition format versions a SERVICE may declare.
SERVICE_DEFINITION_SCHEMA_VERSIONS = (1,)
# The most an upload may be, compressed (the request body).
# (The helper files of a definition may hold up to HELPER_FILES_MAX_TOTAL_BYTES themselves.)
DEFINITION_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
# All the files together, unpacked (the three at their own caps would be 512 KiB), plus the helper
# files' own total.
DEFINITION_UNPACKED_MAX_BYTES = 400 * 1024 + 1024 * 1024
DEFINITION_YAML_MAX_BYTES = 128 * 1024
DEFINITION_README_MAX_BYTES = 128 * 1024
# The most files an archive may hold (the definition, the entry file and the README
# are the only valid ones; the margin makes a stray file a named refusal, not a count).
DEFINITION_ZIP_MAX_FILES = 8 + 32
# The most entries of any kind (folder entries and macOS junk included) an archive may
# hold: folder entries do not count towards the files above, so this bound keeps a zip of
# a million empty folders a cheap refusal.
DEFINITION_ZIP_MAX_ENTRIES = 1000
# What Finder adds to a zip; ignored on upload.
MACOS_ARCHIVE_JUNK_DIR = "__MACOSX"
MACOS_DS_STORE_FILE = ".DS_Store"
# Unpacked bytes over the upload's own size: above it the archive is a bomb. Only
# checked once the unpacked bytes pass the floor, so a small repetitive file is fine.
DEFINITION_ZIP_MAX_RATIO = 100
DEFINITION_ZIP_RATIO_FLOOR_BYTES = 64 * 1024
DEFINITION_ID_MAX_LENGTH = 63
DEFINITION_YAML_FILE = "definition.yaml"
DEFINITION_README_FILE = "README.md"
# The version an export carries when the record was not imported from a definition.
DEFAULT_DEFINITION_EXPORT_VERSION = "1.0.0"

# --- definition sources -------------------------------------------
#
# A source is an admin-configured HTTPS base URL serving `index.json` and the definition
# files (`backend/definitions/fetch.py`, `backend/services/definition_sources.py`). It is
# fetched directly by the backend, only when an admin asks.
#
# The cached catalogue is refreshed by the catalogue route when older than this; an explicit
# Refresh always fetches. Nothing fetches in the background.
DEFINITION_SOURCE_CATALOG_STALE_SECONDS = 15 * 60
# `index.json` and its shape: bytes read while streaming, and counts.
DEFINITION_INDEX_MAX_BYTES = 512 * 1024
DEFINITION_INDEX_MAX_DEFINITIONS = 500
DEFINITION_INDEX_MAX_VERSIONS = 200
# Each fetch: connect, read (between chunks) and the whole request including redirects.
DEFINITION_SOURCE_CONNECT_TIMEOUT_SECONDS = 5.0
DEFINITION_SOURCE_READ_TIMEOUT_SECONDS = 15.0
DEFINITION_SOURCE_TOTAL_TIMEOUT_SECONDS = 30.0
# Same-origin redirects followed per request; a cross-origin one is refused.
DEFINITION_SOURCE_MAX_REDIRECTS = 3
DEFINITION_SOURCE_NAME_MAX_LENGTH = 100
DEFINITION_SOURCE_URL_MAX_LENGTH = 2048
DEFINITION_SOURCE_TOKEN_MAX_BYTES = 4096
DEFINITION_SOURCES_MAX = 20
# A stored `fetch_error` is one short sentence.
DEFINITION_SOURCE_ERROR_MAX_CHARS = 300
# Private (RFC 1918) addresses are allowed - an internal mirror lives on one. Refused whatever
# the environment: loopback, link-local (cloud metadata included), unspecified, multicast,
# reserved, the cloud metadata addresses that are not link-local, and CollHive's own networks the
# backend can know (the defaults of the sandbox pool, the `sandbox` and `egress` networks).
DEFINITION_SOURCE_DENIED_NETWORKS: tuple[str, ...] = (
    "169.254.169.254/32",
    "fd00:ec2::254/128",
    "168.63.129.16/32",
    "100.100.100.200/32",
    "fd20:ce::254/128",
    # IPv6 forms that embed an IPv4 address (as the egress proxy refuses them).
    "2002::/16",
    "2001::/32",
    DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL,
    "172.31.255.128/26",
    "172.31.255.192/26",
)

# --- live view (a running tool call streams JPEG frames and status lines to the chat) -----------
#
# The limits a service's or an environment's streaming tools run under. The admin sets the two on
# the record (`stream_max_fps`, `stream_max_frame_bytes`); a definition states them too. CollHive's
# own ceilings are the MAX values: a setting never goes above them.
STREAM_MAX_FPS_MIN = 1
STREAM_MAX_FPS_MAX = 30
DEFAULT_STREAM_MAX_FPS = 10
# The most tools one service's `stream.tools` may name.
SERVICE_STREAM_TOOLS_MAX = 64
STREAM_MAX_FRAME_BYTES_MIN = 16 * 1024
STREAM_MAX_FRAME_BYTES_MAX = 2 * 1024 * 1024
DEFAULT_STREAM_MAX_FRAME_BYTES = 512 * 1024

# The channel a streaming call writes to (the runner's side: `backend/sandbox_runner/stream_*.py`).
# Whatever a setting says, these hold: nothing a tool writes can raise them.
# The environment variables of a call that may stream: the channel's directory (unset: it may not),
# and the limits a shell command (`collhive-stream`) can read.
STREAM_ENV = "COLLHIVE_STREAM"
STREAM_ENV_MAX_FPS = "COLLHIVE_STREAM_MAX_FPS"
STREAM_ENV_MAX_FRAME_BYTES = "COLLHIVE_STREAM_MAX_FRAME_BYTES"
STREAM_ENV_KINDS = "COLLHIVE_STREAM_KINDS"
# The two kinds of a live view: JPEG frames and one-line status texts.
STREAM_KINDS = ("frame", "text")
# The directory a call's channel lives in, one per call (a service call: its uid; an environment
# command: its call id), made by the relay with mode 0700 and removed with the call.
STREAM_DIR_PREFIX = "/tmp/collhive-stream-"
# A status line is cut to this many characters (the shims) and refused above it (the runner).
STREAM_TEXT_MAX_CHARS = 300
# A call id on the wire: a short opaque token (it names a directory and a URL path).
# The boundary of a live view's `multipart/x-mixed-replace` body: the runner writes it, the
# backend relays it under the same one.
STREAM_MULTIPART_BOUNDARY = "collhive-stream"
STREAM_CALL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
# Viewers of one call's stream at once, and the records one viewer may fall behind by before the
# oldest is dropped (the live view shows the newest).
STREAM_SUBSCRIBERS_MAX = 8
STREAM_SUBSCRIBER_QUEUE = 4
# What the runner holds of the channel at once: the largest record (a frame at its ceiling) and
# a little over. A channel that needs more is broken and is closed.
STREAM_RELAY_BUFFER_BYTES = STREAM_MAX_FRAME_BYTES_MAX + 64 * 1024
# The largest piece `collhive-stream frames` hands over: STREAM_CHUNK_BYTES, which is
# STREAM_CHUNK_READS reads of a pipe (64 KiB each). A chunk grows by reads until it ends a frame, or
# holds STREAM_CHUNK_BYTES less one read (so the next read still fits), or STREAM_CHUNK_MAX_READS
# reads were made (a tool writing a byte at a time costs its own sandbox the forks, no more).
STREAM_CHUNK_READS = 8
STREAM_CHUNK_BYTES = STREAM_CHUNK_READS * 64 * 1024
STREAM_CHUNK_MAX_READS = 256
STREAM_HEADER_MAX_BYTES = 32
# The largest file one record may be in the spool (a header and a frame at its ceiling): the
# relay refuses a bigger one unread, so a file never carries more than one maximum record.
STREAM_RECORD_MAX_BYTES = STREAM_HEADER_MAX_BYTES + STREAM_MAX_FRAME_BYTES_MAX

# What the calls together may make the runner's one event loop do. One runner serves every
# sandbox and a call controls every byte its relay hands over, so the work is bounded for the
# WHOLE runner, however many calls and however hostile, in three parts, which together stay within
# about a quarter of one core:
#  - reading the relays' output: STREAM_RAW_BYTES_PER_SECOND. Reading 512 MiB off a socket costs
#    0.75 s of the loop thread (680 MiB per CPU-second, asyncio streams over a socket pair; Docker's
#    exec stream demux adds to it), so 64 MiB/s is about 10 % of a core, and is the most one honest
#    stream can send (30 fps of 2 MiB frames);
#  - building records: STREAM_RECORDS_PER_SECOND. The record parser handles tiny records at
#    2.7 MB/s (2.7 us a record, so 12000 a second is about 3 %); the honest maximum of one relay
#    is about a thousand (30 frames and 30 lines a second, and 32 chunks of `collhive-stream
#    frames` per frame);
#  - handling them (the JPEG splitter, 2.0 MB/s on its worst shape against 1500 MB/s for honest
#    frames): STREAM_PARSE_CPU_FRACTION, 10 % of a core, charged as the loop thread's CPU time.
# Each is a total for the runner, divided between the relays MAX-MIN FAIRLY (water-filling, four
# times a second): a relay that uses less than an equal share frees the rest for the ones that
# want more, so an idle kept process or a trickle costs what it uses (a little over its measured
# rate over STREAM_USAGE_WINDOW_SECONDS). A relay that is new (the first STREAM_NEW_RELAY_SECONDS),
# kept waiting for STREAM_DEMAND_WAITING_FRACTION of the last window (it would read more if it
# could; a trickle's small debt now and then is not that) wants everything. A relay that has used
# its share is PAUSED, not closed: the runner stops reading its exec stream until its share has
# refilled (the reader sleeps at most STREAM_PAUSE_MAX_SECONDS at a time and asks again, reading
# only when the debt is paid), and its output waits in the pipe. The relay copies one record per
# spool file, in an envelope the runner checks holds exactly one record, so a relay's records a
# second are bounded by the files it copies and each is charged from its envelope header. Every
# byte and record read is charged (a relay owes the debt of the piece it just read, so a new relay
# has no free burst), so the total converges to the cap. A paused relay's writers never wait
# either: they drop what they would add while the spool holds STREAM_SPOOL_BACKLOG_FRAMES frames'
# worth of bytes (of the call's own frame size) or STREAM_SPOOL_BACKLOG_FILES records, so the
# spool in the sandbox's tmpfs stays within a few frames. Over its parse share a relay's valid
# frames and lines are dropped (counted). A relay is closed only for data that is malformed or
# larger than its kind allows.
STREAM_PARSE_CPU_FRACTION = 0.10
STREAM_PARSE_BURST_SECONDS = 0.05
STREAM_RAW_BYTES_PER_SECOND = 64 * 1024 * 1024
STREAM_RECORDS_PER_SECOND = 12000
STREAM_USAGE_WINDOW_SECONDS = 2.0
STREAM_NEW_RELAY_SECONDS = 1.0
STREAM_DEMAND_WAITING_FRACTION = 0.2
STREAM_SHARE_BURST_SECONDS = 0.1
# The least a relay is granted of each total (and the margin of its demand): taken out of the
# total before the rest is shared, never added on top of it.
STREAM_SHARE_FLOOR_FRACTION = 0.001
# The reader's longest sleep between asking whether its debt is paid (short, so the end of a
# call's drain is not held up by a sleep that began before it).
STREAM_PAUSE_MAX_SECONDS = 0.1
# The most the end-of-call drain reads past the relay's debt (the drain itself is bounded in time
# by STREAM_RELAY_DRAIN_SECONDS; this bounds what it may read in that time).
STREAM_DRAIN_MAX_BYTES = 8 * 1024 * 1024
# What an honest drain carries is the spool backlog (STREAM_SPOOL_BACKLOG_FILES records, or
# STREAM_SPOOL_BACKLOG_FRAMES frames of the call's size): the drain reads past the debt up to
# that plus this slack in bytes and STREAM_DRAIN_MAX_RECORDS records (the backlog and the end
# answer, with margin), whichever is spent first.
STREAM_DRAIN_SLACK_BYTES = 64 * 1024
STREAM_DRAIN_MAX_RECORDS = 80
STREAM_SPOOL_BACKLOG_FRAMES = 4
STREAM_SPOOL_BACKLOG_FILES = 64
# The latest slot (a writer's newest frame that the full spool refused, see stream_channel.py) holds
# one more frame, which the end-of-call drain must have room for.
STREAM_LATEST_SLOT_FRAMES = 1
# A kept process whose channel was closed gets a fresh one for a later request, at most this
# often (the process's environment names the same directory, so it need not restart), and the
# request waits at most STREAM_RESTART_WAIT_SECONDS for the old relay to be gone.
STREAM_RESTART_SECONDS = 60.0
STREAM_RESTART_WAIT_SECONDS = 1.0
# How long the runner waits for the relay to say it is ready (else the call runs without a
# channel), and for it to hand over what was written before the call ended.
STREAM_RELAY_READY_SECONDS = 3.0
STREAM_RELAY_DRAIN_SECONDS = 2.0

# --- service tool extraction ---------------------------------
#
# The context API version this backend provides. The shims (the in-process runtime a service's
# code runs on) report the in-process API version, 5 (the stdio MCP bridge, which has no
# in-process API, keeps 2). The listing accepts every number in SERVICE_LISTING_CONTEXT_APIS.
# 1: tools, credentials, secrets, files. 2: adds the persistent data folder (`storage`,
# COLLHIVE_DATA_DIR) and the `forget_user` hook. 3: adds service daemons (`daemons`) and
# service build-time files (`files`), and, for a service of this version with network access, the
# egress proxy variables in every call and daemon: HTTPS_PROXY / https_proxy and NO_PROXY /
# no_proxy (never HTTP_PROXY: plain http stays on proxychains). A service is of this version when
# its published revision has daemons or build-time files (the stored revision does not keep the
# `requires.context_api` it was imported with).
# Rule: a definition field or a runtime feature that
# an older CollHive cannot handle raises this number (for a service) or `definition_schema`, so
# that the older CollHive reports "needs a newer CollHive" instead of failing on the unknown field.
# 4: adds the live view of a tool call (the definition's `stream` block, `context.stream_frame` /
# `stream_text`); the shims report it.
# 5: adds the read-only `context.streaming` (true when this call has a live-view channel); the
# shims report it.
# 6: adds helper files (the definition's `helpers`): small text files that ship with the service,
# sit beside the entry file (a Python service `import`s them, a Node service imports them with a
# relative path) and are versioned with the code; the shims report it.
# 7: adds secret inputs: a tool parameter the author marks as secret receives the value the employee
# typed in an ``ask_user`` secret question (never the model), and ``context.secret_origin(name)``
# says the site the employee named; the shims report it.
# 8: adds definition settings: ``context.settings["NAME"]`` holds the value an admin set in Studio
# for a setting the definition declares (a boolean, an integer, a number, a string or a list);
# a declared secret setting stays in ``context.secrets``. The shims report it.
SERVICE_CONTEXT_API_VERSION = 8
# The first context API with the data folder: a service definition with a `storage` block must
# require at least this (refused at import otherwise).
SERVICE_STORAGE_MIN_CONTEXT_API = 2
# The first context API with daemons: a service definition with a `daemons` list must require at
# least this (refused at import otherwise).
SERVICE_DAEMONS_MIN_CONTEXT_API = 3
# The first context API with build-time files: a service definition with a `files` list must
# require at least this (refused at import otherwise). Daemons and files both arrive in 3, which
# has not shipped in a release yet, so no new number is needed.
SERVICE_FILES_MIN_CONTEXT_API = 3
# The first context API with a live view: a service definition with a `stream` block must require
# at least this (refused at import otherwise).
SERVICE_STREAM_MIN_CONTEXT_API = 4
# The first context API with `context.streaming`: an export whose code reads it declares at least
# this, not the current version, so a later bump never makes such exports over-strict.
SERVICE_STREAMING_FLAG_MIN_CONTEXT_API = 5
# The first context API with helper files: a service definition with `helpers` must require at
# least this (refused at import otherwise), and an export with helpers declares exactly this.
SERVICE_HELPERS_MIN_CONTEXT_API = 6
# The first context API with secret inputs: a service definition whose tool declares one must
# require at least this (refused at import otherwise).
SERVICE_SECRET_MIN_CONTEXT_API = 7
# The first context API with definition settings: a service definition with `settings` must
# require at least this (refused at import otherwise).
SERVICE_SETTINGS_MIN_CONTEXT_API = 8
# The listing versions the extraction accepts. A REBUILD revision (`rebuild_of`) is claimed by its
# stored image hash without re-checking it against the service's current hashes, so one queued
# before an upgrade (or by a not yet upgraded instance) can run an image already built with the
# previous shim, which reports 1 (or 2). All are valid listings (2 and 3 add nothing a listing
# carries).
SERVICE_LISTING_CONTEXT_APIS = (1, 2, 3, 4, 5, 6, 7, 8)
# The entry file's name under /work in the extraction (and, later, the call)
# sandbox, per runtime.
SERVICE_SOURCE_FILE_PYTHON = "service.py"
SERVICE_SOURCE_FILE_NODE = "service.mjs"
# A stdio MCP service's source is its launch spec (YAML). Its definition
# entry file is `launch.yaml`; the sandbox gets the spec as JSON, `launch.json` under /work
# (the bridge has no YAML parser, and the backend has validated the spec).
SERVICE_SOURCE_FILE_STDIO_MCP = "launch.yaml"
SERVICE_LAUNCH_JSON_FILE = "launch.json"
# Where the image puts the MCP package (a venv for pip, an npm global prefix) and CollHive's
# bridge (backend/service_runtime/mcp). The bridge starts `<prefix>/bin/<program>`.
SERVICE_MCP_PREFIX = "/opt/collhive/mcp"
SERVICE_MCP_BRIDGE = "/opt/collhive/runtime/mcp/bridge.py"
# List mode may run this long (author code runs at import), seconds.
SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS = 60
# The extraction sandbox's short lease (the runner's minimums): one a crashed
# worker leaves behind is swept within minutes.
SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS = 60
SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS = 300
# Bounds on what an author's code can make us store or show. The list-mode
# document (the shim prints one line) is refused above the first; a tool's
# description and serialized input schema above the next two; a stored
# revision `error` (author text, shown to admins) is clipped to one line of
# the last, and the stderr tail an error carries to the one before it.
SERVICE_TOOL_LIST_MAX_BYTES = 512 * 1024
SERVICE_TOOL_DESCRIPTION_MAX_CHARS = 2000
# A stdio MCP service's tools are an existing server's own: their
# descriptions are often long (they are written for models), and their names follow the
# server's own grammar. Code services keep the two limits above.
SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS = 8000
SERVICE_MCP_TOOL_NAME_PATTERN = r"[A-Za-z0-9_-]{1,64}"
SERVICE_TOOL_SCHEMA_MAX_BYTES = 32 * 1024
SERVICE_REVISION_STDERR_TAIL_CHARS = 400
SERVICE_REVISION_ERROR_MAX_CHARS = 1000
# How often the orchestrator checks every service has a revision for its
# current source and image (heals a shim bump or a lost revision), seconds.
ORCHESTRATOR_REVISION_RECONCILE_INTERVAL_SECONDS = 300.0

# --- service calls in the runner ------------------------------
#
# A call runs as its own numeric uid in the service's one sandbox: the runner
# picks it from this fixed pool, which must stay disjoint from every uid on
# the host and in any image (RLIMIT_NPROC counts a uid host-wide, there being
# no user-namespace remap). A pool uid has no passwd entry.
SERVICE_CALL_UID_MIN = 200000
SERVICE_CALL_UID_MAX = 200999
# Processes AND threads one call may hold (`prlimit --nproc`): contains a fork
# bomb with no capability. The container's pids limit for a service sandbox is
# SERVICE_SANDBOX_PIDS_BASE plus this for every allowed concurrent call, so one
# call's bomb can never starve a cleanup exec or another call of pids.
SERVICE_CALL_NPROC = 64
SERVICE_SANDBOX_PIDS_BASE = 64
# The limit is a per-service setting (migration 0186): a headless browser needs
# about 130 threads per call. `SERVICE_CALL_NPROC` is its default; the container's pids limit is
# SERVICE_SANDBOX_PIDS_BASE + max_concurrent_calls * the service's value.
DEFAULT_SERVICE_CALL_NPROC = SERVICE_CALL_NPROC
SERVICE_CALL_NPROC_MIN = 64
SERVICE_CALL_NPROC_MAX = 512
# The label carrying a service sandbox's per-call limit; a sandbox without it (made before the
# setting existed) has the default.
ENVIRONMENT_LABEL_SERVICE_CALL_NPROC = "collhive.service_call_nproc"
# A service's optional persistent data folder (migration 0203): one named Docker volume per
# service on its runner, mounted at `SERVICE_DATA_DIR` in the service's container and kept
# across container removal, idle cleanup, runner restarts and new versions. CollHive never
# reads its contents. `size_mb` is the limit the runner will measure and lock over later.
DEFAULT_SERVICE_STORAGE_MB = 512
SERVICE_STORAGE_MB_MIN = 16
SERVICE_STORAGE_MB_MAX = 10240

# --- service daemons -----------------------------------------------------------------------
# Long-running processes a service's container keeps up between calls (context API 3).
SERVICE_DAEMONS_MAX = 4
SERVICE_DAEMON_NAME_PATTERN = r"^[a-z][a-z0-9-]{0,31}$"
SERVICE_DAEMON_ARGV_MAX_TOKENS = 64
SERVICE_DAEMON_ARGV_TOKEN_MAX_CHARS = 1024
SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS = 60
SERVICE_DAEMON_READY_TIMEOUT_MIN_SECONDS = 1
SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS = 600
DEFAULT_SERVICE_DAEMON_MEMORY_MIB = 256
SERVICE_DAEMON_MEMORY_MIB_MIN = 16
SERVICE_DAEMON_MEMORY_MIB_MAX = 8192
DEFAULT_SERVICE_DAEMON_MAX_PROCESSES = 64
SERVICE_DAEMON_MAX_PROCESSES_MIN = 1
SERVICE_DAEMON_MAX_PROCESSES_MAX = 1024
SERVICE_DAEMON_ENV_MAX = 32
SERVICE_DAEMON_ENV_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
SERVICE_DAEMON_ENV_VALUE_MAX_CHARS = 4096
# A daemon runs as its own uid (and gid), right after the call pool's range, so neither a call's
# cleanup nor the post-stop reaper can mistake it for a leftover (`sandbox_runner.docker_backend`).
# ONE pool for the whole runner, one uid per live daemon (not per index in each sandbox):
# `RLIMIT_NPROC` counts a uid host-wide, so two sandboxes sharing a daemon uid would share its
# process limit. The reaper's skip range runs from the call pool's first uid to the last daemon
# uid, so the two ranges must stay adjacent.
SERVICE_DAEMON_UID_POOL_SIZE = 1000
SERVICE_DAEMON_UID_MIN = SERVICE_CALL_UID_MAX + 1
SERVICE_DAEMON_UID_MAX = SERVICE_DAEMON_UID_MIN + SERVICE_DAEMON_UID_POOL_SIZE - 1
# Set on a sandbox that has daemons (its value: how many); a sandbox without it is built and
# behaves exactly as before.
ENVIRONMENT_LABEL_SERVICE_DAEMONS = "collhive.service_daemons"
# Set (value "1") on a sandbox whose calls and daemons get the egress proxy's HTTPS_PROXY (its
# service is of context API 3 and it has network access). Read back on adoption; a sandbox made
# by an older runner has none, so it reads as false and behaves exactly as before.
ENVIRONMENT_LABEL_SERVICE_PROXY_ENV = "collhive.service_proxy_env"
# The last bytes of a daemon's combined stdout and stderr the runner keeps, in memory only.
SERVICE_DAEMON_LOG_BUFFER_BYTES = 64 * 1024
# A daemon that exits is restarted in place after BASE * 2**(failures-1) seconds, at most CAP;
# after this many failures in a row it is `exhausted`. The count resets once a run stayed up
# STABLE seconds.
SERVICE_DAEMON_RESTART_BACKOFF_BASE_SECONDS = 1.0
SERVICE_DAEMON_RESTART_BACKOFF_CAP_SECONDS = 60.0
SERVICE_DAEMON_MAX_CONSECUTIVE_FAILURES = 5
SERVICE_DAEMON_STABLE_SECONDS = 60.0
# The ready check is tried every POLL seconds until the daemon's `timeout_seconds`, then (so a
# slow start is still noticed) every SLOW; one try is bounded by CHECK_TIMEOUT.
SERVICE_DAEMON_READY_POLL_SECONDS = 0.25
SERVICE_DAEMON_READY_SLOW_POLL_SECONDS = 2.0
SERVICE_DAEMON_READY_CHECK_TIMEOUT_SECONDS = 5.0
# A daemon is sent SIGTERM and given this long before the container (and with it every process)
# is removed.
SERVICE_DAEMON_STOP_GRACE_SECONDS = 3.0
# How much of a daemon's log goes into the error of a call that failed because of it.
SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS = 2000
# A daemon whose container was replaced once and exhausted again is `failed` for the service
# (calls run without it) for this long, until a new revision or an admin's restart; the same
# window is how long the one replacement counts.
SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS = 30 * 60
# What is remembered of a revision's daemons (services.daemon_state) is dropped, once the revision
# is not the published one, when nothing was recorded for it for this long.
SERVICE_DAEMON_STATE_KEEP_SECONDS = 24 * 3600
# How much of a daemon's output the admin's status page shows (the end of it).
SERVICE_DAEMON_STATUS_LOG_CHARS = 8000
# --- workspace daemons ------------------------------------------------------------------------
# A workspace (execution environment) may declare up to `SERVICE_DAEMONS_MAX` daemons: the same
# fields, the same supervision, the same runner-wide uid pool as a service's. What differs: the
# daemons live inside the sandbox of ONE session, so their memory and processes are counted
# INSIDE the sandbox's own limits, and a force-stop restarts them (see ARCHITECTURE.md).
# A workspace with daemons must leave at least this much memory (MiB) and this many processes
# of the sandbox's own for its commands; checked when it is saved and whenever the size changes.
WORKSPACE_DAEMONS_MIN_FREE_MEMORY_MIB = 256
WORKSPACE_DAEMONS_MIN_FREE_PROCESSES = 64
# The sandbox keeps each daemon's definition in a container label so a restarted runner can start
# them again (the runner has no database). Docker and containerd cap a label's size, so one
# daemon's compact JSON is at most this many bytes.
WORKSPACE_DAEMON_MAX_JSON_BYTES = 3000
# Set on a sandbox that has daemons (its value: how many) and read back on adoption; a sandbox
# without it is built and behaves exactly as before. `..._UIDS` lists the daemon uids in order,
# `..._PREFIX` + index holds each daemon's definition as compact JSON.
ENVIRONMENT_LABEL_DAEMONS = "collhive.daemons"
ENVIRONMENT_LABEL_DAEMON_UIDS = "collhive.daemon_uids"
ENVIRONMENT_LABEL_DAEMON_PREFIX = "collhive.daemon."
# Set to "1" on a sandbox whose create carried daemon stdin (a workspace's secret settings). It is
# only a marker, never the value: the stdin is held in the runner's memory, so a restarted runner
# cannot give it to the daemons again and ends the sandbox instead of starting them without it.
ENVIRONMENT_LABEL_DAEMON_STDIN = "collhive.daemon_stdin"
# The group the daemons share with the sandbox user: `/work` of a sandbox with daemons belongs to
# it, is group-writable and setgid, and both the commands and the daemons hold it (`GroupAdd`),
# so what a daemon writes there is readable (and, with the daemon's umask, writable) by the
# tools. Outside the call and daemon uid pools and the data folder's own group.
WORKSPACE_DAEMON_WORK_GID = 199100
# Every command of a sandbox with daemons gets this variable: compact JSON
# `{"<name>": {"generation": N, "state": "ready" | "restarting" | "exhausted" | "stopped"}}`.
ENVIRONMENT_DAEMONS_ENV = "COLLHIVE_DAEMONS"
# The note that starts the next call's result after the daemons were restarted (a force-stop, a
# crash, an admin's restart or a runner restart), and the quiet line under a stopped turn.
WORKSPACE_DAEMONS_RESTARTED_NOTE = (
    "The workspace's background processes ({names}) were restarted, so their state "
    "(sign-ins, open pages) was lost."
)
# After a runner restart adopts a sandbox, its daemons' generation counts from here plus the
# seconds the sandbox has lived: above the few a session's daemons normally reach, growing with
# every adoption, so a tool never mistakes a new process for an old one; and a small number.
WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE = 100
# HOME and TMPDIR of a workspace daemon's ready check: a directory that always exists.
WORKSPACE_DAEMON_CHECK_DIR = "/tmp"
# How long a file tool (read, write, list) waits for the daemons that are starting or restarting
# before it fails naming the daemon (an exec waits within its own timeout instead).
WORKSPACE_DAEMON_FILE_WAIT_SECONDS = 120.0
# How often the exec route of the runner looks at whether the caller is still there.
SANDBOX_RUNNER_DISCONNECT_POLL_SECONDS = 0.2
# How long the explicit stop of a command waits for it to unwind before reaping.
SANDBOX_RUNNER_EXEC_CANCEL_WAIT_SECONDS = 10.0
# How long the runner remembers a stop (and a finished command's id): a stop that arrives before
# its command registered still cancels it, and a stop that arrives after it ended does nothing.
SANDBOX_RUNNER_EXEC_STOP_MEMORY_SECONDS = 10.0
# The explicit stop of a command is short: it is sent while the turn is being stopped.
SANDBOX_RUNNER_EXEC_CANCEL_REQUEST_SECONDS = 30.0
# What a file tool's request may take: the runner can first wait for the daemons
# (`WORKSPACE_DAEMON_FILE_WAIT_SECONDS`), and then does the operation.
SANDBOX_RUNNER_FILE_REQUEST_EXTRA_SECONDS = 30.0

# Where the folder is mounted, and the env var that tells the service's code.
SERVICE_DATA_DIR = "/data"
SERVICE_DATA_ENV = "COLLHIVE_DATA_DIR"
# The group that owns the folder (mode 2770, setgid): every call runs as its own pool uid, so
# the folder is shared through this gid, which each call process holds as a supplementary group.
SERVICE_DATA_GID = 199000
# The runner's volume name is this prefix plus the service id; labels on the volume.
SERVICE_DATA_VOLUME_PREFIX = "collhive-svc-data-"
SERVICE_DATA_LABEL_SERVICE_ID = "collhive.service_id"
# Labels of a service's SANDBOX with a data folder: the size limit (MB) it was created with, and
# `1` when the folder is mounted read-only because it was full at creation (see `service_data`).
SERVICE_DATA_LABEL_SIZE_MB = "collhive.service_data_size_mb"
SERVICE_DATA_LABEL_READONLY = "collhive.service_data_readonly"
# `1` on a sandbox created with the folder writable although it may be full (a `forget_user` hook
# call's): the sweep re-locks it only once it has no call in flight.
SERVICE_DATA_LABEL_UNLOCKED = "collhive.service_data_unlocked"
# The env var that tells the service's code its folder is full and mounted read-only.
SERVICE_DATA_READONLY_ENV = "COLLHIVE_DATA_READONLY"
# The runner measures its data volumes on its sweep (Docker's `GET /system/df?type=volume`),
# bounded by this timeout; a measurement older than the max age is not trusted for a create.
SERVICE_DATA_MEASURE_TIMEOUT_SECONDS = 45.0
SERVICE_DATA_MEASURE_MAX_AGE_SECONDS = 180.0
# The backend's reconcile of the runners' data volumes: how often, and how long a volume with no
# service must be seen as an orphan before it is removed (a service created on one backend
# instance and listed by another is never "unknown" for minutes).
SERVICE_DATA_RECONCILE_INTERVAL_SECONDS = 300
SERVICE_DATA_RECONCILE_START_DELAY_SECONDS = 20
SERVICE_DATA_ORPHAN_GRACE_SECONDS = 900
# The `forget_user` hook (a service removes a deleted employee's data from its folder): the
# worker looks for due jobs this often and takes at most this many per pass (it goes on at once
# while a pass was full); one call may run this long (a wipe takes longer than a tool call, so
# the service's own call timeout does not apply); a job that fails waits
# BASE * 2**(attempts-1) seconds, at most CAP, and is retried for ever (the data must go); one
# that has failed this many times shows on the service's page. A job another pass took is not
# taken again for the claim lease.
SERVICE_FORGET_WORKER_INTERVAL_SECONDS = 30
SERVICE_FORGET_BATCH_SIZE = 50
SERVICE_FORGET_HOOK_TIMEOUT_SECONDS = 300
SERVICE_FORGET_PARALLELISM = 8
SERVICE_FORGET_BACKOFF_BASE_SECONDS = 60
SERVICE_FORGET_BACKOFF_CAP_SECONDS = 3600
SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS = 3
SERVICE_FORGET_CLAIM_LEASE_SECONDS = 900
SERVICE_FORGET_ERROR_MAX_CHARS = 300
# Cleanup after a call: `kill -9 -1` rounds until no process of the uid is
# left, each exec bounded; after this many failed cleanups in a row the
# sandbox is destroyed (fail closed).
SERVICE_CALL_CLEANUP_ROUNDS = 10
SERVICE_CALL_CLEANUP_EXEC_TIMEOUT_SECONDS = 10.0
SERVICE_CALL_CLEANUP_ROUND_PAUSE_SECONDS = 0.1
SERVICE_CALL_CLEANUP_FAILURES_MAX = 3
# At shutdown the runner waits this long for pending call cleanups.
SANDBOX_RUNNER_SHUTDOWN_SETTLE_SECONDS = 30.0
# One uid's whole cleanup is bounded by this (rounds and all), so the pre-call
# first-use cleanup and the post-call one have a known worst case.
SERVICE_CALL_CLEANUP_TOTAL_SECONDS = 20.0
# What a runner client adds to a call's own timeout before giving up on the
# answer: the first-use cleanup of up to SERVICE_CALL_CLEANUP_FAILURES_MAX
# uids happens before the call starts (the post-call cleanup runs after the
# answer is sent), plus the usual margin.
SERVICE_CALL_CLIENT_MARGIN_SECONDS = (
    SERVICE_CALL_CLEANUP_FAILURES_MAX * SERVICE_CALL_CLEANUP_TOTAL_SECONDS + 15.0
)
# The tail of a call's stderr returned with its outcome (bytes); the output
# cap itself is the runner's exec cap (ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES).
SERVICE_CALL_STDERR_MAX_BYTES = 16 * 1024
# Where a service sandbox with network access finds its proxychains-ng config
# (written at start, owned by the sandbox user, read-only for call uids).
SERVICE_PROXYCHAINS_CONF_PATH = "/tmp/collhive-proxychains.conf"
# The label carrying a service sandbox's concurrent-call cap (its presence
# marks the sandbox as a service sandbox).
ENVIRONMENT_LABEL_SERVICE_MAX_CALLS = "collhive.service_max_concurrent_calls"
# The shim's list and run commands per runtime, absolute so nothing an
# author's packages put on $PATH can stand in for them: the image venv's
# python (where the `collhive` module's .pth lives) and node with the shim's
# script, then the entry file under /work. One definition for both modes.
SERVICE_PYTHON_BIN = "/opt/collhive/python/bin/python3"
SERVICE_NODE_BIN = "/usr/bin/node"
_SERVICE_ENTRY = {
    "python": f"{ENVIRONMENT_WORK_DIR}/{SERVICE_SOURCE_FILE_PYTHON}",
    "node": f"{ENVIRONMENT_WORK_DIR}/{SERVICE_SOURCE_FILE_NODE}",
    "stdio_mcp": f"{ENVIRONMENT_WORK_DIR}/{SERVICE_LAUNCH_JSON_FILE}",
}
SERVICE_LIST_COMMANDS: dict[str, tuple[str, ...]] = {
    "python": (SERVICE_PYTHON_BIN, "-I", "-m", "collhive._list", _SERVICE_ENTRY["python"]),
    "node": (SERVICE_NODE_BIN, "/opt/collhive/runtime/node/list.mjs", _SERVICE_ENTRY["node"]),
    "stdio_mcp": (
        SERVICE_PYTHON_BIN,
        "-I",
        SERVICE_MCP_BRIDGE,
        "list",
        _SERVICE_ENTRY["stdio_mcp"],
    ),
}
SERVICE_RUN_COMMANDS: dict[str, tuple[str, ...]] = {
    "python": (SERVICE_PYTHON_BIN, "-I", "-m", "collhive._run", _SERVICE_ENTRY["python"]),
    "stdio_mcp": (SERVICE_PYTHON_BIN, "-I", SERVICE_MCP_BRIDGE, "run", _SERVICE_ENTRY["stdio_mcp"]),
    "node": (SERVICE_NODE_BIN, "/opt/collhive/runtime/node/run.mjs", _SERVICE_ENTRY["node"]),
}

# --- process sessions ------------------------------------------
#
# A runtime listed here may be kept open across calls: the runner starts the program once
# (under a uid leased for the session, `prlimit`ed like a call) and sends it one request at a
# time, one JSON line each, reading one JSON line back. The runner knows no protocol: the
# program (the bridge's `serve` mode for a stdio MCP service) is the caller's business, and a
# later shim serve mode only has to add its entry here.
SERVICE_SESSION_COMMANDS: dict[str, tuple[str, ...]] = {
    "stdio_mcp": (
        SERVICE_PYTHON_BIN,
        "-I",
        SERVICE_MCP_BRIDGE,
        "serve",
        _SERVICE_ENTRY["stdio_mcp"],
    ),
}
# The runtimes whose service may be set to `per_user` (a rule of the service layer; widen it
# together with SERVICE_SESSION_COMMANDS).
SERVICE_SESSION_RUNTIMES = frozenset(SERVICE_SESSION_COMMANDS)
# A session key is an opaque hash the backend computes (hex).
SERVICE_SESSION_KEY_PATTERN = r"^[a-f0-9]{32,128}$"
# Opaque labels the caller attaches to a session (an admin view lists them back): a few short
# texts, never a credential.
SERVICE_SESSION_META_MAX_ENTRIES = 8
SERVICE_SESSION_META_KEY_MAX_CHARS = 32
SERVICE_SESSION_META_VALUE_MAX_CHARS = 256
# The settings of a service's process lifecycle (migration 0182). `per_user` keeps one
# process per (employee, credential, revision, settings) between calls.
DEFAULT_SERVICE_SESSION_IDLE_SECONDS = 600
SERVICE_SESSION_IDLE_MIN_SECONDS = 60
SERVICE_SESSION_IDLE_MAX_SECONDS = 86400
DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS = 3600
SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS = 300
SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS = 86400
# Kept-open processes per container. Each holds one of the container's call slots for its
# whole life (so the memory check of holds), hence the same 1..64 wire range as the
# concurrent calls and the same memory rule (`service_max_concurrent_calls_allowed`).
DEFAULT_SERVICE_MAX_WARM_SESSIONS = 5
SERVICE_MAX_WARM_SESSIONS_MIN = 1
SERVICE_MAX_WARM_SESSIONS_MAX = 64
# How often the runner looks for sessions past their idle or lifetime window (a request also
# checks the one it is about to reuse, so expiry never depends on this).
SANDBOX_SESSION_SWEEP_INTERVAL_SECONDS = 5.0

# --- service calls ---------------------------------------------
#
# The result document a call's shim writes is capped at this many bytes (sent
# as `limits.max_document_bytes`): below the runner's exec output cap (1 MiB by
# default), so an over-large result is the shim's `result_too_large`, not the
# runner's `output_limit`.
SERVICE_CALL_MAX_DOCUMENT_BYTES = 900 * 1024
# --- the file bridge ----------------------------------------------------
# The files one service call may read (the employee's attachments its tool
# arguments name) and send (`context.send_file`), each way: at most this many
# raw bytes in all. They travel inside the call's stdin and result document as
# base64 (the isolation between concurrent calls is the kernel's, so no file
# path is shared between them), so the limit is lower than the 32 MiB a file
# may be elsewhere (ENVIRONMENT_FILE_MAX_BYTES): both the shim and the runner
# hold the encoded file in memory. A sent file is also held to the answer's own
# budget (ENVIRONMENT_OUTPUT_MAX_FILES files, ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES).
SERVICE_CALL_FILES_MAX_BYTES = 16 * 1024 * 1024
SERVICE_CALL_FILES_MAX_COUNT = ENVIRONMENT_OUTPUT_MAX_FILES
# What the encoded files add to a call's request body and to its output: base64
# is 4/3 of the raw size, plus a margin for the JSON around each file. The runner
# raises its JSON-body limit for `/calls`, and its output cap for a call, by this
# much, so a file is never cut off or silently dropped by those caps.
SERVICE_CALL_FILES_WIRE_BYTES = SERVICE_CALL_FILES_MAX_BYTES * 4 // 3 + 1024 * 1024
# The most a service call's output (stdout and stderr together) may be before the
# runner stops it: the result document (<= SERVICE_CALL_MAX_DOCUMENT_BYTES, logs
# included), the files' wire size, and some room for stderr. Its own cap, NOT the
# runner's exec cap (ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES, an operator's setting for
# environments), so raising that never widens a service call.
SERVICE_CALL_OUTPUT_MAX_BYTES = (
    SERVICE_CALL_MAX_DOCUMENT_BYTES + SERVICE_CALL_FILES_WIRE_BYTES + 256 * 1024
)
# The largest `POST /sandboxes/{id}/calls` body the runner reads: the JSON cap
# plus the files' allowance (the call's stdin document carries the files it may read).
SANDBOX_RUNNER_MAX_CALL_BYTES = SANDBOX_RUNNER_MAX_JSON_BYTES + SERVICE_CALL_FILES_WIRE_BYTES
# A sent file's name, as shown in a refusal the model reads.
SERVICE_CALL_FILE_NAME_IN_ERROR_MAX_CHARS = 80
# A call that meets a sandbox at its concurrent-call cap (the runner's `busy`)
# retries for this long, polling this often, then fails naming the limit.
SERVICE_CALL_QUEUE_WAIT_SECONDS = 10.0
SERVICE_CALL_BUSY_POLL_SECONDS = 0.25
# Text from the service's code that reaches the model or a record is clipped:
# a deliberate `ToolError` message (the tool-error policy's sanitiser cuts what
# it feeds back at 500 characters, framing included, so the message stays well
# under that), and a crash's exception type.
SERVICE_TOOL_ERROR_MESSAGE_MAX_CHARS = 300
SERVICE_CRASH_TYPE_MAX_CHARS = 100
# The most characters of a failed call's text the tool-error policy feeds back to
# the model (`_sanitize_error_for_model` cuts at this). A service's framed
# `tool_error` is fitted to it per call so the closing fence survives.
TOOL_ERROR_FEEDBACK_MAX_CHARS = 500
# A service's display name is shown in a framed error at most this long.
SERVICE_NAME_IN_ERROR_MAX_CHARS = 80
# A rejected OAuth token is refreshed once and the call retried; but when the
# employee consented to this service within this many seconds, the token is
# fresh and a second consent would only loop: the rejection is terminal.
SERVICE_FRESH_CONSENT_WINDOW_SECONDS = 600
# The admin-only part of a `service_call` trace row (logs, a crash's message and
# traceback): each piece is clipped, and the whole part is bounded.
SERVICE_CALL_ADMIN_LOG_LINES_MAX = 100
SERVICE_CALL_ADMIN_TEXT_MAX_CHARS = 16000
# What the model is told, per outcome.
SERVICE_OUT_OF_MEMORY_MESSAGE = (
    "The tool ran out of memory (a call may use about {limit} MiB) and was stopped; it may have "
    "partly run. Ask for less data or a smaller file."
)
SERVICE_CRASH_MESSAGE = (
    "The tool failed with an internal error ({type}). "
    "Retrying with the same input will likely fail again."
)
SERVICES_UNAVAILABLE_MESSAGE = (
    "Services are not available here: no sandbox runner is configured, so this tool cannot "
    "run. Tell the user the tool could not be used and continue without it."
)
# The crash type shown when the call left no readable result document (killed,
# an exit before the shim wrote, a forged or malformed document).
SERVICE_CRASH_NO_DOCUMENT_TYPE = "ProcessExit"
SERVICE_CRASH_MALFORMED_TYPE = "MalformedResult"
SERVICE_SANDBOX_LOST_MESSAGE = (
    "The service's sandbox was lost during the call; it may have partly run."
)
# How the container of a service is told apart in the runner's list: its
# `session_id` label is `<install>.svc-<container id>`.
SERVICE_CONTAINER_LABEL_PREFIX = "svc-"

# The throwaway sandbox a test boots: a short lease, so one a crashed test
# leaves behind is swept by the runner within minutes.
ENVIRONMENT_TEST_SANDBOX_IDLE_TTL_SECONDS = 120
ENVIRONMENT_TEST_SANDBOX_MAX_LIFETIME_SECONDS = 600
# The bound on each check the test runs in the sandbox.
ENVIRONMENT_TEST_CHECK_TIMEOUT_SECONDS = 30.0
# The file the write/read round trip uses, under /work.
ENVIRONMENT_TEST_SMOKE_FILE = ".collhive-test-smoke"
# A check's output kept in its result (stdout/stderr, each).
ENVIRONMENT_TEST_DETAIL_MAX_CHARS = 2000

# ---------------------------------------------------------------------------
# Execution-environment sessions in chat
# ---------------------------------------------------------------------------
# A session is one sandbox per (conversation, environment), or per
# (automation run, environment): `environment_sessions`, owned by
# `backend/services/environment_sessions.py`; the tool dispatch is
# `backend/environments/dispatch.py`.

# How long a tool call waits for its session to start: the image (a build
# the orchestrator runs, when the image is not ready) plus the sandbox, or a
# racing call's start. Past it the call fails with a tool error naming the
# wait. Resolved and validated once, at import: a number of seconds from 1
# to ENVIRONMENT_SESSION_START_TIMEOUT_MAX_SECONDS.
ENV_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS = "ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS"
DEFAULT_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS = 120.0
ENVIRONMENT_SESSION_START_TIMEOUT_MAX_SECONDS = 3600.0


def _parse_environment_session_start_timeout() -> float:
    value = env_float(
        ENV_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS,
        DEFAULT_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS,
    )
    if not 1 <= value <= ENVIRONMENT_SESSION_START_TIMEOUT_MAX_SECONDS:
        raise ValueError(
            f"{ENV_ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS}={value!r} must be from 1 to "
            f"{ENVIRONMENT_SESSION_START_TIMEOUT_MAX_SECONDS:.0f} seconds."
        )
    return value


ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS = _parse_environment_session_start_timeout()

# The global ceiling on live sessions (every environment together):
# `system_config.environment_max_sandboxes_total`, admin-editable (decision
# 2026-10-14), CHECK 1..1000. The default also applies when the
# singleton row is missing.
DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL = 20
ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN = 1
ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX = 1000

# The rules file is rejected (every connection refused) past this size. It
# holds the worst case: ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX sandboxes, each
# with a full allowlist (entries at their longest, plus quotes and a comma),
# its subnet key and the rule's own keys, and a generous denied_networks list
# (an IPv6 CIDR is at most 43 characters, plus quotes and a comma).
EGRESS_RULES_FILE_DENIED_NETWORKS_BUDGET = 4096
EGRESS_RULES_FILE_MAX_BYTES = (
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX
    * (EGRESS_RULE_MAX_ENTRIES * (EGRESS_RULE_ENTRY_MAX_LENGTH + 3) + 200)
    + EGRESS_RULES_FILE_DENIED_NETWORKS_BUDGET * 48
    + 1024
)

# The `pg_advisory_xact_lock` key that serializes every session start's
# global count (the per-environment count is serialized by the environment
# row's FOR UPDATE, taken first). Grep before reusing this literal.
ENVIRONMENT_SESSIONS_LOCK_KEY = 793_000_003_135

# How often a call that met a racing start polls the winner's row.
ENVIRONMENT_SESSION_WAIT_POLL_SECONDS = 0.5

# The `pg_advisory_xact_lock` key that serializes writes of the groups' security-profile
# precedence (a group create takes the next number, a reorder rewrites them all).
# Grep before reusing this literal.
GROUP_PRECEDENCE_LOCK_KEY = 974_000_002_191

# The orchestrator loop reconciles live sessions with the runner's
# sandboxes this often (both directions).
ENVIRONMENT_SESSION_RECONCILE_INTERVAL_SECONDS = 60.0
# A session still `starting` this long after it was created is dead (its
# start is bounded by ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS; its process
# died mid-start): the owner's next call ends it `start_failed` and starts
# afresh, it stops counting toward the ceilings, and the reconcile ends it
# too.
ENVIRONMENT_SESSION_STARTING_STALE_MARGIN_SECONDS = 30.0
ENVIRONMENT_SESSION_STARTING_STALE_SECONDS = (
    ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS + ENVIRONMENT_SESSION_STARTING_STALE_MARGIN_SECONDS
)

# Ending sessions outside a tool call (a deleted conversation or
# environment, a finished automation run, the reconcile): the runner's
# deletes are best effort and bounded by this, all together; the runner's
# lease is the backstop.
ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS = 10.0

# The admin's sandbox View page and "Recently ended" list.
# "Recently ended" shows sessions that ended within this many days (older
# ended rows are kept and their View links keep working); paged
# `ENVIRONMENT_SESSION_ENDED_PAGE_SIZE` at a time, at most `..._MAX` per request.
ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS = 7
ENVIRONMENT_SESSION_ENDED_PAGE_SIZE = 25
ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX = 100
# A View page lists at most this many tool calls / files in / files out
# (newest first; `truncated` says so).
ENVIRONMENT_SESSION_VIEW_LIST_MAX = 200
# A tool call belongs to a session from its start until the owner's next
# session of the environment starts, or, when none did, this long after the
# session ended: the call that ended it (`session_end`, an admin Stop during a
# running command) is recorded just after the end.
ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS = 120

# What one environment tool result captures (and the trace keeps): each of
# stdout/stderr is clipped to this many characters, its start and its end
# around a marker (the runner's own cap, ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
# applies first), `truncated` says so. The model is sent less: the per-model
# tool result cap cuts this capture again.
ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS = 256 * 1024
# read_file returns at most this many bytes of the file (decoded as UTF-8,
# invalid bytes replaced), `truncated` says so; write_file refuses content
# larger than ENVIRONMENT_WRITE_FILE_MAX_BYTES (UTF-8). The runner's own
# ENVIRONMENT_FILE_MAX_BYTES (32 MiB) bounds both first.
ENVIRONMENT_READ_FILE_MAX_BYTES = 256 * 1024
ENVIRONMENT_WRITE_FILE_MAX_BYTES = 1024 * 1024
# A path a file tool accepts, at most this long.
ENVIRONMENT_FILE_PATH_MAX_CHARS = 1024
# The `exec` built-in's timeout (it has no tool row to carry one).
ENVIRONMENT_EXEC_TOOL_TIMEOUT_SECONDS = 300.0

# ---------------------------------------------------------------------------
# Built-in tools (decision 2026-10-20)
# ---------------------------------------------------------------------------
# The one `mcp_servers` row of kind 'builtin' that exposes the code-defined
# tool library (`backend/builtin_tools`), seeded at boot. Its display name is
# only a default: when an admin already has a tool source by that name (display
# names are unique, case-insensitive) the seed picks the next free
# "Built-in tools (N)"; the row is found by its kind, never by its name.
BUILTIN_SERVER_DISPLAY_NAME = "Built-in tools"
# `download_file`'s per-tool admin setting: the largest file, measured on the
# DECODED bytes, in MB (1 MB = 1024 * 1024 bytes). Range 1-100, default 25.
BUILTIN_DOWNLOAD_MAX_FILE_MB_DEFAULT = 25
BUILTIN_DOWNLOAD_MAX_FILE_MB_MIN = 1
BYTES_PER_MB = 1024 * 1024
# No higher than one answer can carry in files (the turn's output collector,
# ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES), so the setting can never promise more
# than a turn can deliver.
BUILTIN_DOWNLOAD_MAX_FILE_MB_MAX = ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES // BYTES_PER_MB
# A file name (the part before the extension) `download_file` accepts, in
# characters; longer is a tool error the model can act on.
BUILTIN_DOWNLOAD_FILENAME_MAX_CHARS = 120
# The chat skill tools (decision 2026-10-20): the longest name,
# "What it should do" text, "Expects" hint and tool list the model may send in
# one create/update call. Bounds on what a model writes, not on the Teach a
# skill screen's own fields.
BUILTIN_SKILL_NAME_MAX_CHARS = 120
BUILTIN_SKILL_DESCRIPTION_MAX_CHARS = 4000
BUILTIN_SKILL_EXPECTS_MAX_CHARS = 300
BUILTIN_SKILL_TOOLS_MAX = 50

# The chat automation tools (decision 2026-11-23): bounds on what the
# model sends in one call (the name's is the column's own), how many of the caller's
# automations one list returns, and how many tools one call may approve.
BUILTIN_AUTOMATION_NAME_MAX_CHARS = 255
BUILTIN_AUTOMATION_PROMPT_MAX_CHARS = 8000
BUILTIN_AUTOMATION_LIST_MAX = 50
BUILTIN_AUTOMATION_APPROVE_TOOLS_MAX = 50
BUILTIN_AUTOMATION_RECENT_RUNS = 5
# How long a secret handed to the reveal box under an answer is kept
# (`messages.secret_items`, sealed with the owner's key) before the housekeeping pass drops it
# - or until the employee dismisses it, whichever comes first.
MESSAGE_SECRET_TTL_SECONDS = 24 * 60 * 60
# At most this many secret items one answer holds (a webhook automation mints two).
MESSAGE_SECRET_MAX_ITEMS = 8

# The longest next-prompt suggestion ``suggest_next_prompt`` accepts
# (after newlines are collapsed and the text trimmed); a longer one is refused
# with a sentence telling the model to shorten it. A suggestion is a short,
# one-line message, not a draft.
BUILTIN_SUGGESTED_PROMPT_MAX_CHARS = 200

# The longest ``request`` ``suggest_save_as`` accepts - the one line the chip
# sends as the employee's next message. Over it is refused with a sentence telling the
# model to shorten it.
BUILTIN_SAVE_AS_REQUEST_MAX_CHARS = 300

# Decisions 2026-10-29: the ``ask_user`` built-in tool. The limits
# on what the model may put in one question (a call outside them is refused back
# to the model with a sentence, so it can retry), the longest "Other" text an
# employee may submit, and how long a paused question waits before the turn
# resumes as if Skip had been pressed.
ASK_USER_QUESTION_MAX_CHARS = 300
ASK_USER_MIN_OPTIONS = 2
ASK_USER_MAX_OPTIONS = 6
ASK_USER_LABEL_MAX_CHARS = 80
ASK_USER_DESCRIPTION_MAX_CHARS = 200
ASK_USER_OTHER_TEXT_MAX_CHARS = 1000
# A secret question (``ask_user`` with ``secret``): decision 2026-12-29. The label the card shows
# above the field, the longest value the masked field takes, and how many secrets one turn may
# hold (each is sealed on the turn's prompt row until the turn ends).
ASK_USER_SECRET_LABEL_MAX_CHARS = 80
ASK_USER_SECRET_MAX_CHARS = 1024
ASK_USER_SECRET_MAX_PER_TURN = 4
# How long a typed value is kept at most, from the moment it was given: a turn still paused (a
# tool-limit card, the desktop) past it loses the value, and a later use is refused.
ASK_USER_SECRET_MAX_AGE_SECONDS = 60 * 60
# The placeholder the model gets for a secret: ``secret:N``.
ASK_USER_SECRET_PLACEHOLDER_PREFIX = "secret:"
# A tool may declare at most this many inputs as secret (``x-collhive-secret``).
ENVIRONMENT_TOOL_SECRET_INPUTS_MAX = 2
# A workspace tool's secret inputs reach it on its stdin, as one JSON object
# ``{"collhive_stdin": 1, "inputs": {"<input>": {"value": ..., "origin": ...}}}``; the runner's exec
# request carries it as ``stdin`` (base64 of at most this many bytes).
ENVIRONMENT_SECRET_STDIN_VERSION = 1
# Room for the secret inputs of a call and every secret setting of its workspace (16 of 8 KiB).
SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES = 256 * 1024
# What a delivered secret is replaced with wherever it shows in a call's result.
SECRET_SCRUB_MARKER = "[secret]"
# A workspace that takes secrets (a declared tool has a secret input) offers no model-written code:
# the command tool stays off, file writing is not offered, helpers are neither synced nor saved.
WORKSPACE_TAKES_SECRETS_EXEC_MESSAGE = (
    "This workspace takes secrets, so the command tool must stay off."
)
WORKSPACE_TAKES_SECRETS_HELPERS_MESSAGE = (
    "Helpers are off in this workspace because it takes secrets: no code written by the "
    "assistant runs there."
)
WORKSPACE_TAKES_SECRETS_NOTICE = (
    "The command tool, file writing and helpers are off because this workspace takes secrets."
)
USER_CHOICE_EXPIRY_SECONDS = 24 * 60 * 60

# --- definition settings --------------------------------------------------------------------
#
# A definition (a workspace or a service) declares `settings`: named values an admin sets in
# Studio and every call gets. Names are those of a secret (`SERVICE_SECRET_NAME_PATTERN`).
DEFINITION_SETTINGS_MAX = 32
DEFINITION_SECRET_SETTINGS_MAX = 16
DEFINITION_SETTING_LABEL_MAX_CHARS = 80
DEFINITION_SETTING_HELP_MAX_CHARS = 300
DEFINITION_SETTING_CHOICES_MIN = 2
DEFINITION_SETTING_CHOICES_MAX = 20
DEFINITION_SETTING_CHOICE_MAX_CHARS = 80
DEFINITION_SETTING_TEXT_MAX_CHARS = 1000
DEFINITION_SETTING_LIST_ITEMS_MAX = 50
DEFINITION_SETTING_LIST_ITEM_MAX_CHARS = 200
# A workspace's ordinary setting reaches each call's (and each daemon's) environment as
# COLLHIVE_SETTING_<NAME>.
DEFINITION_SETTING_ENV_PREFIX = "COLLHIVE_SETTING_"
# The most environment variables an exec request may carry, and the most bytes in all.
SANDBOX_RUNNER_EXEC_ENV_MAX = 64
SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES = 64 * 1024
# What the ordinary settings of ONE definition may take in that environment, counted at each type's
# largest value (a declaration whose worst case is over this is refused when it is saved or
# imported, so no value an admin can later set can overflow the runner's limit above).
DEFINITION_SETTINGS_ENV_BUDGET_BYTES = 48 * 1024
# What the secret settings may take of the stdin document a call or a daemon reads (the runner's
# ``SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES``), less this much kept for the call's own secret inputs.
DEFINITION_SETTINGS_STDIN_HEADROOM_BYTES = 16 * 1024
# The key a workspace's secret settings take in the stdin object a declared tool reads.
ENVIRONMENT_STDIN_SECRETS_KEY = "secrets"
# What the model is told when a required setting is not set (the call is refused before dispatch).
DEFINITION_SETTING_MISSING_MESSAGE = (
    "This tool needs an administrator to set {labels} in Studio before it can be used. "
    "Tell the user."
)

# Decisions 2026-10-31: "Ask before running". A tool that asks pauses
# the turn on a card; no answer within this many seconds counts as Decline (the
# existing sweep resumes the turn). The card shows at most
# TOOL_CONFIRM_MAX_ARGUMENTS arguments, each value shortened to
# TOOL_CONFIRM_VALUE_MAX_CHARS characters (the full arguments are in the trace
# and audit row of the call, exactly as for any call).
TOOL_CONFIRM_EXPIRY_SECONDS = 24 * 60 * 60
TOOL_CONFIRM_MAX_ARGUMENTS = 12
TOOL_CONFIRM_VALUE_MAX_CHARS = 200

# What the model is told when the employee declined (or did not answer within
# 24 hours): the call did NOT run.
TOOL_CONFIRM_DECLINED_MESSAGE = (
    "The user declined to let you run {tool} (on {server}); it was NOT run and nothing "
    "changed. Do not try the same call again. Carry on without it, or say in your answer "
    "what you could not do and why."
)
TOOL_CONFIRM_EXPIRED_MESSAGE = (
    "The user did not answer the request to run {tool} (on {server}) within 24 hours, so "
    "it was treated as declined: it was NOT run and nothing changed. Do not try the same "
    "call again. Carry on without it, or say in your answer what you could not do and why."
)
# An unattended automation step cannot ask: a tool that asks runs only if the
# automation's owner approved it for that step.
TOOL_CONFIRM_NOT_PREAPPROVED_MESSAGE = (
    "{tool} (on {server}) asks for the user's approval before it runs, and nobody can "
    "approve it here: its owner has not approved it for this automation step. It was NOT "
    "run and nothing changed. Do not try again; say in your answer that this step needs "
    "that tool approved in the automation's settings."
)
# An AI step of an employee's own automation calls a tool that WRITES (mutating, or
# not classified read-only) its owner has not approved for that step.
AUTOMATION_WRITE_NOT_APPROVED_MESSAGE = (
    "{tool} (on {server}) makes changes, and its owner has not approved it for this automation "
    "step, so it was NOT run and nothing changed. Do not try again; say in your answer that this "
    "step needs that tool approved on the automation's page."
)
# The workspace switch "Allow automations to write" is off.
AUTOMATION_WRITES_DISABLED_MESSAGE = (
    "{tool} (on {server}) makes changes, and this workspace does not allow automations to "
    "write, so it was NOT run and nothing changed. Do not try again; say in your answer that "
    "automations cannot make changes here."
)
# A call that must always be confirmed by the employee (a non-empty
# `approve_tools`) made where nobody can be asked.
TOOL_CONFIRM_FORCED_UNASKABLE_MESSAGE = (
    "This call lets tools run without anyone watching, so the user must confirm it, and "
    "nobody can be asked here. It was NOT run and nothing changed. Do not try again."
)
# The carry-on turn of a run resumed after a tool card.
RESUME_TOOL_APPROVED_INSTRUCTION = (
    "The user approved your request to run a tool and it ran; its result is the tool "
    "result above. Continue the request."
)
RESUME_TOOL_DECLINED_INSTRUCTION = (
    "The user declined to let you run the tool you asked for (or did not answer); it was "
    "not run. Continue as best you can without it, or say what you could not do."
)

# ---------------------------------------------------------------------------
# The bus: live chat frames, control messages and the
# user channel between processes, behind `backend.bus.Bus`.
# ---------------------------------------------------------------------------

# Which `Bus` backend this process uses - a closed set validated at startup
# (`backend.bus.resolve_bus_backend`, like BLOB_STORE: an unrecognised value,
# an explicit empty one included, refuses to boot). Only `postgres`
# (LISTEN/NOTIFY) exists.
ENV_BUS_BACKEND = "BUS_BACKEND"
DEFAULT_BUS_BACKEND = "postgres"
# The direct Postgres URL the bus's ONE dedicated LISTEN connection uses.
# Unset: DATABASE_URL. Needed only when DATABASE_URL goes through PgBouncer in
# transaction mode, which does not support LISTEN.
ENV_BUS_DATABASE_URL = "BUS_DATABASE_URL"

# Text chunks of one conversation are merged into one notification: flushed at
# most this often, or as soon as the merged text reaches the byte budget, and
# always before any other frame of the turn.
BUS_CHUNK_FLUSH_SECONDS = 0.05
BUS_CHUNK_FLUSH_BYTES = 4096
# A frame whose notification would not fit the backend's payload limit is
# stored in `bus_payloads`; the reaper deletes a row older than this.
BUS_PAYLOAD_TTL_SECONDS = 300

# The Admin Assistant's files (`admin_chat_files`, migration 0183): a file
# the admin attaches to a prompt, or one a tool produced (an export, a file a Try it sent). Held
# encrypted with the admin's key for a day, then the bytes are dropped (the chip stays, marked
# expired); a conversation reset deletes them at once. One file is at most what a service tool can
# read in one call (the Try it limit); the definition tools hold a definition to their own, lower
# DEFINITION_UPLOAD_MAX_BYTES.
ADMIN_CHAT_FILE_MAX_BYTES = 16 * 1024 * 1024
ADMIN_CHAT_FILE_TTL_SECONDS = 24 * 60 * 60
# Files whose bytes are held at once, per conversation (an upload nobody sent yet counts).
ADMIN_CHAT_FILE_MAX_LIVE = 40
# Files one prompt may carry.
ADMIN_CHAT_FILE_MAX_PER_PROMPT = 10
# The LISTEN connection's reconnect backoff (seconds, doubling up to the cap).
BUS_RECONNECT_BACKOFF_INITIAL_SECONDS = 0.1
BUS_RECONNECT_BACKOFF_MAX_SECONDS = 5.0
# How long a control message that expects an answer (a Stop from another
# process) waits for the process that owns the turn.
BUS_CONTROL_ACK_TIMEOUT_SECONDS = 2.0
# A turn that needs the user's desktop asks the bus whether any process holds
# it; none accepting within this long counts as "no desktop" (the turn pauses).
BUS_RELAY_PRESENCE_TIMEOUT_SECONDS = 2.0
# A turn's last frames are waited for (locally delivered) this long before its
# task ends, so its origin socket never misses the closing frames.
BUS_DELIVERY_BARRIER_SECONDS = 3.0
# Per-subscriber outbox of a chat socket (frames waiting for its sender task);
# a subscriber that falls this far behind is dropped.
BUS_SUBSCRIBER_OUTBOX_SIZE = 2000

# --- Turn liveness (dead-turn detection) -----------------------
# A turn whose process died stops beating. Past this age (two beats and a
# margin - shorter than CHAT_TURN_HEARTBEAT_STALE_SECONDS, which stays the rule
# for prompts stored) another process may end the attempt under its
# claim, keeping the checkpoint (Continue stays offered).
CHAT_TURN_DEAD_AFTER_SECONDS = 2 * CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS + 15
# The owning process publishes a small `turn_alive` frame on the conversation's
# channel this often; a client following a turn it did not start re-reads the
# conversation once nothing arrived for longer than the dead-after bound.
CHAT_TURN_LIVENESS_INTERVAL_SECONDS = CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS
# "Connected" means a NOTIFY on a process-private channel came back through the
# LISTEN connection within this long (re-checked after every connect and as the
# 30 s ping): a pooler that accepts LISTEN and delivers nothing counts as down.
BUS_PROBE_TIMEOUT_SECONDS = 3.0
# A holder of the desktop sends a keepalive this often while a relayed call is
# open; the requester gives the call up as "result lost" after this many
# missed intervals.
BUS_RELAY_KEEPALIVE_SECONDS = 5.0
BUS_RELAY_KEEPALIVE_MISSES = 3

# --- runner workers -------------------------------------
# How often a chat runner looks at the queue even without a wake-up: NOTIFY
# gives a fast pickup, this poll guarantees one (a notification reaches only the
# connections listening at that moment). Resolved and validated once, at import.
ENV_CHAT_RUNNER_POLL_SECONDS = "CHAT_RUNNER_POLL_SECONDS"
DEFAULT_CHAT_RUNNER_POLL_SECONDS = 3.0


def _parse_chat_runner_poll_seconds() -> float:
    value = env_float(ENV_CHAT_RUNNER_POLL_SECONDS, DEFAULT_CHAT_RUNNER_POLL_SECONDS)
    if value <= 0:
        raise ValueError(
            f"{ENV_CHAT_RUNNER_POLL_SECONDS}={value!r} must be > 0 - a runner that "
            "never polls would miss every prompt whose wake-up it was not listening for."
        )
    return value


CHAT_RUNNER_POLL_SECONDS = _parse_chat_runner_poll_seconds()

# `/api/health`'s `chat_runner` check is not ok when the oldest queued turn has
# waited longer than this (queued turns while capacity is free nowhere).
ENV_CHAT_QUEUE_STALL_SECONDS = "CHAT_QUEUE_STALL_SECONDS"
DEFAULT_CHAT_QUEUE_STALL_SECONDS = 60.0


def _parse_chat_queue_stall_seconds() -> float:
    value = env_float(ENV_CHAT_QUEUE_STALL_SECONDS, DEFAULT_CHAT_QUEUE_STALL_SECONDS)
    if value <= 0:
        raise ValueError(f"{ENV_CHAT_QUEUE_STALL_SECONDS}={value!r} must be > 0.")
    return value


CHAT_QUEUE_STALL_SECONDS = _parse_chat_queue_stall_seconds()

# A chat runner records that it is alive (`chat_runners.heartbeat_at`) this
# often; one that has not for CHAT_RUNNER_DEAD_AFTER_SECONDS (three beats and a
# margin) is not alive, and housekeeping deletes its row after
# CHAT_RUNNER_REAP_AFTER_SECONDS.
CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS = 5.0
CHAT_RUNNER_DEAD_AFTER_SECONDS = 3 * CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS + 5
CHAT_RUNNER_REAP_AFTER_SECONDS = 600

# Platform activity: every process writes one
# `process_activity` row (its pool, who holds each connection, the model and
# tool calls in flight) this often, overwriting it in place; a row not
# refreshed for PROCESS_ACTIVITY_STALE_SECONDS (a crashed process never
# deletes its own) is removed by housekeeping. Constants, not env vars.
PROCESS_ACTIVITY_INTERVAL_SECONDS = 5.0
PROCESS_ACTIVITY_STALE_SECONDS = 60
# The most chat turns the platform-activity view lists (the totals
# still count every turn; the response says `turns_truncated`).
PLATFORM_ACTIVITY_TURNS_LIMIT = 500

# Postgres truncates `application_name` at 63 bytes. A process names its
# connections `collhive-<role>-<host>-<pid>`; the bus's LISTEN connection adds
# this suffix to it, so the process name itself is kept this much shorter.
POSTGRES_APPLICATION_NAME_MAX_BYTES = 63
BUS_LISTEN_APPLICATION_NAME_SUFFIX = ":listen"
# The LISTEN connection's name when the process gives none (tests, tools).
DEFAULT_BUS_APPLICATION_NAME = "collhive-bus"

# A turn whose runner died is put back on the queue from its
# checkpoint at most this many times; after that it ends failed (Continue and
# Retry offered). A graceful hand-off at shutdown is not counted.
CHAT_TURN_MAX_AUTO_CONTINUES = 2

# How many queued turns a runner looks at per claim pass (oldest first); a user
# at their running-turns limit is skipped, so a queue of one user's prompts
# cannot hide another user's behind this window.
CHAT_RUNNER_CLAIM_WINDOW = 64

# A runner's DB pool: a turn holds a pooled connection only for
# its short database work, never across a model, tool or sandbox wait, so the
# pool is sized for the turns' DB bursts, not for their count - one connection
# per this many slots - plus the heartbeat/claim/presence headroom
# (POOL_HEADROOM). Two slots per connection (at four slots per connection the
# measured start-up burst and 23% of samples ran on overflow, and the beats and
# checkpoints share this pool). Measured in
# backend/tests/integration/test_chat_runner_pool.py.
CHAT_RUNNER_SLOTS_PER_CONNECTION = 2

# How long a runner shutdown waits for running turns before handing the rest
# back to the queue. Inside the shared LOOP_SHUTDOWN_TIMEOUT_SECONDS budget
# (3.0 s): this drain, the 0.5 s the cancelled turns get to hand themselves back,
# and CHAT_RUNNER_HANDBACK_WAIT_SECONDS for those writes to land.
CHAT_RUNNER_DRAIN_SECONDS = 1.5
CHAT_RUNNER_HANDBACK_WAIT_SECONDS = 0.5

# Ollama reports a model's context length only through
# ``POST /api/show``, one call per model. Discovery lists ids without it; the
# call is made only for the model being added or the saved models being
# refreshed, this many at a time, each bounded by the timeout.
OLLAMA_SHOW_CONCURRENCY = 4
OLLAMA_SHOW_TIMEOUT_SECONDS = 10.0

# A provider's model list can span pages (Anthropic defaults to 20
# per page, Gemini to 50). Ask for the largest page and follow at most this
# many; a list still going after that is "truncated" and the unmatched saved
# models are reported "not checked", never "not found".
DISCOVERY_PAGE_SIZE = 1000
DISCOVERY_MAX_PAGES = 10


# A debug payload (`_messages_to_debug`, backend/agents/llm.py) cuts a long tool result or reply at
# this many characters. The Admin Assistant's secret scrub reads it too: a cut can leave the start
# of a secret at the end of a string (backend/admin_agent/scrub.py).
DEBUG_TRUNCATION_CHARS = 500


# --- the live view, the backend's half ----------------------------------------------------
# A live view's access handle (an HMAC-signed value in the `tool_live` frame, sent back by the
# client in a request body): its format version, the seconds it is honoured past the call's own
# timeout (a client that opens late), and the HKDF-style label that separates its key from every
# other use of the signing secret.
LIVE_VIEW_HANDLE_VERSION = 1
LIVE_VIEW_HANDLE_MARGIN_SECONDS = 30
LIVE_VIEW_HANDLE_KEY_LABEL = b"collhive live view handle v1"
# Relays of live views one web process serves at once (each holds one connection to a runner).
LIVE_VIEW_RELAYS_MAX = 256
#: How many of those one user may hold, so one employee cannot fill the process for the others.
LIVE_VIEW_RELAYS_PER_USER_MAX = 8
#: How long an open waits for the runner to register the call's stream (the announcement goes out
#: before the runner has started the relay), and how often it asks.
LIVE_VIEW_OPEN_WAIT_SECONDS = 10.0
LIVE_VIEW_OPEN_POLL_SECONDS = 0.25
#: The runner remembers the calls that ended (or ran with no channel) so it can tell a viewer
#: "ended" (410) from "not started yet" (404): at most this many ids, each for this long.
STREAM_ENDED_REMEMBER_MAX = 4096
STREAM_ENDED_REMEMBER_SECONDS = 300.0
# The kept last frames of one answer (outside the answer's `send_file` allowance) and the length
# of a kept frame's file name.
LIVE_VIEW_FRAME_FILES_MAX = 8
LIVE_VIEW_FILE_NAME_MAX_CHARS = 64
# The shim version (`SERVICE_RUNTIME_VERSION` recorded on a service image's build) from which a
# service image can stream: an older image never gets a stream spec.
SERVICE_STREAM_MIN_RUNTIME_VERSION = 3
# The part a relay reads at most from the runner (a frame at its ceiling and its head).
LIVE_VIEW_PART_MAX_BYTES = STREAM_MAX_FRAME_BYTES_MAX + 1024

# --- phone and desktop notifications (Web Push) ---------------------------------------------------
# Decision 2026-12-30: the installed chat can notify the employee when a turn finished or waits
# for them, or an automation delivered or failed (`backend/services/push_notifications.py`).
#: How long a push service keeps an undelivered notification (RFC 8030 `TTL`): a stale "answer
#: ready" is not delivered hours later.
PUSH_TTL_SECONDS = 300
#: The whole of one send to a push service (name lookup, connection, request and answer) ends
#: within this long, however slowly the service answers.
PUSH_SEND_TIMEOUT_SECONDS = 10.0
#: The most sends of one event that run at once.
PUSH_SEND_CONCURRENCY = 8
#: The most sends this PROCESS has in flight at once, across every event and employee: a device
#: that answers slowly holds a socket for up to the timeout above, and the rest wait.
PUSH_SEND_PROCESS_CONCURRENCY = 16
#: An open chat window counts as "looking at the conversation" while its last presence report is
#: this fresh; the chat repeats the report at `PUSH_PRESENCE_HEARTBEAT_SECONDS`, so a socket that
#: died without saying so stops suppressing notifications after at most this long.
PUSH_PRESENCE_FRESH_SECONDS = 150
PUSH_PRESENCE_HEARTBEAT_SECONDS = 60
#: The most chat windows (sockets) of one employee that hold a presence row at once; a window
#: beyond it is simply not recorded (a notification then goes out: fail open).
PUSH_PRESENCE_WINDOWS_PER_USER_MAX = 20
#: A presence row this old is certainly dead (its socket was cut without closing): removed
#: whenever a new window reports, so rows never pile up.
PUSH_PRESENCE_REAP_AFTER_SECONDS = 3600
#: The most devices one employee may register, and the bounds of what a client may send.
PUSH_SUBSCRIPTIONS_PER_USER_MAX = 20
PUSH_ENDPOINT_MAX_CHARS = 2048
PUSH_KEY_MAX_CHARS = 256
PUSH_LABEL_MAX_CHARS = 100
#: The notification's text is cut to these (a title never carries message content).
PUSH_TITLE_MAX_CHARS = 120
PUSH_BODY_MAX_CHARS = 160
#: The VAPID `sub` claim when the workspace has no public URL, and the token's lifetime (the
#: push services accept up to 24 hours).
PUSH_VAPID_FALLBACK_SUBJECT = "https://collhive.invalid"
PUSH_VAPID_TOKEN_SECONDS = 12 * 3600
#: Where a notification about an automation run with no conversation of its own opens.
PUSH_FALLBACK_PATH = "/"
#: A push endpoint must be https on a public host. Only a development install (ENVIRONMENT unset,
#: development, dev or test) may allow any http/loopback endpoint, to test against a local stub
#: push service; in any other environment this variable is ignored.
ENV_PUSH_ALLOW_LOCAL_ENDPOINTS = "PUSH_ALLOW_LOCAL_ENDPOINTS"
DEFAULT_PUSH_ALLOW_LOCAL_ENDPOINTS = False
