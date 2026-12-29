# CollHive backend — production image.
#
# Build context MUST be the monorepo root (this Dockerfile lives in
# backend/ but COPYs alembic.ini, which lives at the repo root):
#   docker build -f backend/Dockerfile -t collhive-backend .
# (docker-compose.prod.yml already sets this up.)

# ---------------------------------------------------------------------------
# Base image choice — glibc, NOT Alpine. Do not "optimise" this to Alpine.
# ---------------------------------------------------------------------------
# Checked via `pip download <pkg> --no-deps --only-binary=:all:
# --python-version 313 --platform manylinux_2_28_x86_64 --implementation cp
# --abi cp313` (and the aarch64 equivalent) that prebuilt wheels exist for
# every compiled dependency in requirements.txt on this target — no C/C++
# toolchain is required to install them:
#   - google-re2==1.1.20251105   -> manylinux_2_26/2_28 wheel (x86_64 + aarch64)
#   - asyncpg==0.31.0            -> manylinux2014/2_17/2_28 wheel (both arches)
#   - cryptography==50.0.0       -> manylinux_2_28 wheel, cp311-abi3 (both arches)
#   - psycopg2-binary==2.9.12    -> manylinux2014/2_17 wheel (both arches)
# All of these wheel tags require a glibc runtime (manylinux = glibc-linked).
# Alpine's musl libc cannot load them — pip would silently fall back to
# building from source, which for google-re2 additionally needs the RE2 C++
# library (`libre2-dev`) AND the `pybind11` Python package at build time
# (see its setup.py) — neither present here. Switching this base image to
# `python:3.13-alpine` would break the automation `matches` operator's
# regex engine at image-build time. Keep python:3.13-slim (Debian, glibc).
# These exact versions are now hash-pinned in backend/requirements.lock
#so this verification stays true build-to-build.

# ---------------------------------------------------------------------------
# Stage 1 — install Python dependencies into an isolated venv.
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS deps

# Uv, for installing from the hash-pinned lock — dramatically
# faster than pip for both resolve and install, which matters here because
# this was the slowest layer in the image build. Distroless copy-binary
# rather than `pip install uv`: no extra pip invocation/cache layer in the
# builder, and it can't perturb the venv this stage is about to create.
# This binary never reaches the runtime stage below (COPY --from=deps only
# takes /opt/venv) — the running container has no uv and doesn't need one.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /build

# Only the lock is needed for this stage — keeps the install layer cached
# across app-source-only changes. requirements.txt (the human-authored
# floors) is intentionally NOT copied or installed from here; the lock is
# the sole install source, exactly like `npm ci` never reads package.json's
# ranges directly.
COPY backend/requirements.lock backend/requirements.lock

RUN uv venv /opt/venv
ENV VIRTUAL_ENV="/opt/venv" \
    PATH="/opt/venv/bin:$PATH"

RUN uv pip sync --require-hashes backend/requirements.lock

# ---------------------------------------------------------------------------
# Stage 2 — runtime image.
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

# Non-root user. --system: no login shell, no password, not in /etc/shadow
# rotation — the standard convention for a service account inside a container.
# Uid/gid PINNED at 10001:10001 — this
# image is the first thing in the stack with a WRITABLE bind mount
# (BLOB_DATA_PATH, docker-compose.prod.yml), and a bind mount's source
# directory is created by the Docker daemon (running as root) the first
# time it doesn't exist, owned by whatever uid the daemon used — not by
# this container's "collhive" account, whose uid `useradd --system` (with no
# `--uid`) would otherwise pick from whatever the base image happens to
# have free, and which is NOT guaranteed stable across a base-image bump.
# Pinning it here makes "chown -R 10001:10001 <dir>" a stable, documented,
# one-time operator step (DEPLOYMENT.md's install + upgrade sections,
# collhive.sh) instead of a moving target.
RUN groupadd --system --gid 10001 collhive && \
    useradd --system --uid 10001 --gid collhive --home-dir /app --shell /usr/sbin/nologin collhive

WORKDIR /app

COPY --from=deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# alembic.ini lives at the repo root and its `script_location` +
# `prepend_sys_path` are relative to the process's cwd — WORKDIR must be
# where alembic.ini lives, and `backend` must be importable from there.
COPY alembic.ini ./alembic.ini
COPY backend ./backend

# LOG_DIR defaults to <repo_root>/backend/logs (backend/main.py
# _setup_file_logging) when unset — create it now and hand it to the
# non-root user so the default keeps working without extra config.
RUN mkdir -p /app/backend/logs \
    && chmod +x /app/backend/docker-entrypoint.sh \
    && chown -R collhive:collhive /app

# The shared egress rules directory (backend/constants.py
# EGRESS_RULES_FILE): the sandbox runner writes the rules file here as the
# non-root user, the egress proxy reads it. docker-compose.prod.yml mounts a
# named volume on it; Docker seeds an empty volume with this directory AND its
# owner, so the runner can write on a fresh install.
RUN mkdir -p /run/collhive-egress && chown collhive:collhive /run/collhive-egress && chmod 755 /run/collhive-egress

# The egress proxy's refusal report directory (backend/constants.py EGRESS_REPORTS_FILE): the
# proxy writes the report here as the same non-root user, the sandbox runner reads it
# (read-only mount). Seeded into its named volume the same way.
RUN mkdir -p /run/collhive-egress-reports && chown collhive:collhive /run/collhive-egress-reports && chmod 755 /run/collhive-egress-reports

# Which build this is: set by release-qa.yml, empty for a source
# build. Last layers on purpose, so a new value never invalidates the
# dependency cache. Read once at startup by backend/services/release_info.py.
ARG RELEASE_VERSION=
ARG RELEASE_COMMIT=
ARG RELEASE_BUILT_AT=
ENV RELEASE_VERSION=$RELEASE_VERSION \
    RELEASE_COMMIT=$RELEASE_COMMIT \
    RELEASE_BUILT_AT=$RELEASE_BUILT_AT

USER collhive

EXPOSE 8000

# GET /api/health (backend/api/health.py — router prefix="/api" + route
# "/health"; NOT bare /health). Uses the
# venv's own python instead of curl/wget so the runtime image needs no extra
# apt package for the healthcheck.
#
# Must parse the response body, not just check for a 2xx status: /api/health
# returns HTTP 200 with {"status":"degraded","checks":{"database":"down"}}
# when the database ping fails (see health.py) — a bare urlopen() call only
# raises on a non-2xx status, so it would report this container "healthy"
# with a dead database connection. Exit non-zero unless status == "ok".
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import json,urllib.request,sys; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/health?probe=liveness', timeout=3))['status'] == 'ok' else 1)"

ENTRYPOINT ["/app/backend/docker-entrypoint.sh"]
