# CollHive employee web app (@collhive/web) — production image
#
# COPY sources below are checked against the build context by the
# simulation in `scripts/docker-context.py` (it needs no Docker) — run it
# after touching this file's COPY lines.
#
# Build context MUST be the monorepo root (this app transpiles workspace
# packages under packages/*, and @collhive/api-client is a workspace
# dependency built from source):
#   docker build -f apps/web/Dockerfile -t collhive-web .
# (docker-compose.prod.yml already sets this up.)

FROM node:24-slim AS builder
WORKDIR /repo

# Copy just the workspace manifest files first so `npm ci` is cached across
# app-source-only changes. npm needs every workspace's package.json present
# to resolve the workspace tree, even though this image only builds one app.
COPY package.json package-lock.json ./
COPY apps/admin/package.json apps/admin/package.json
COPY apps/web/package.json apps/web/package.json
COPY packages/api-client/package.json packages/api-client/package.json
COPY packages/brand/package.json packages/brand/package.json
COPY packages/chat-core/package.json packages/chat-core/package.json
COPY packages/chat-ui/package.json packages/chat-ui/package.json
COPY packages/types/package.json packages/types/package.json

RUN npm ci

COPY . .

# NOTE: deliberately NOT `turbo run build` / `npm run codegen` here.
# @collhive/types' codegen script shells out to
# `.venv/bin/python3 backend/export_openapi.py`, which needs the full
# backend Python environment — this is a Node-only build stage and has none
# of that. The generated TS types (packages/types/generated/*.ts) and the
# exported OpenAPI schema (packages/types/schema/openapi.json) are committed
# to git — CI enforces `turbo run codegen && git diff --exit-code` on every
# PR — so the checked-in files in this build context are already correct.
#
# @collhive/api-client ships a built dist/ (package.json "main" points at
# dist/index.cjs) and is NOT in this app's `transpilePackages`, so it must
# be built explicitly. @collhive/chat-ui / @collhive/types / @collhive/brand are
# consumed as source (transpilePackages) and need no build step of their own.
RUN npm run build --workspace=@collhive/api-client

# BACKEND_URL is baked into the compiled standalone server bundle at BUILD
# time — apps/web/next.config.ts's `rewrites()` runs during `next
# build` (Next.js standalone output serializes the resolved config,
# including `_originalRewrites`, directly into apps/web/server.js). It
# is NOT read at container-start time. The default below matches this
# compose stack's internal service name; override with
# `docker compose build --build-arg BACKEND_URL=...` (or `docker build
# --build-arg`) only if the backend is reachable under a different internal
# hostname — a plain `docker run -e BACKEND_URL=...` at container start has
# NO effect on this app.
ARG BACKEND_URL=http://backend:8000
ENV BACKEND_URL=$BACKEND_URL

# Which release this is: the installed app's service worker carries it in its cache name, so a
# new release replaces the old worker. Unset = "dev" (a build from a plain source tree).
ARG RELEASE_COMMIT=
ENV RELEASE_COMMIT=$RELEASE_COMMIT

RUN npm run build --workspace=@collhive/web

# ---------------------------------------------------------------------------
# Runtime stage.
# ---------------------------------------------------------------------------
FROM node:24-slim AS runtime

RUN groupadd --system collhive && \
    useradd --system --gid collhive --home-dir /app --shell /usr/sbin/nologin collhive

WORKDIR /app

# Verified layout (real `next build` with output:"standalone", inspected
# directly — NOT a generic Next.js example):
#   apps/web/.next/standalone/apps/web/server.js  <- entrypoint
#   apps/web/.next/standalone/node_modules/...         <- runtime deps
#   apps/web/.next/static/...                           <- NOT in
#                                                                standalone,
#                                                                copied
#                                                                separately
# apps/web/public holds the installable app's files (the service worker, the
# offline page, the icons); `next build` standalone does not copy it, so it
# is copied separately below, like the static assets.
# Workspace packages (@collhive/chat-ui, @collhive/types, @collhive/api-client,
# etc.) are NOT traced into a separate node_modules/@collhive/ — this app's
# Turbopack build bundles them directly into the compiled server chunks
# under apps/web/.next/server/chunks/. Confirmed by running the copied
# standalone output exactly as below and requesting a real page (/login)
# plus one of its emitted /_next/static/chunks/*.js assets — 200 on both,
# no "Cannot find module" errors.
COPY --from=builder --chown=collhive:collhive /repo/apps/web/.next/standalone ./
COPY --from=builder --chown=collhive:collhive /repo/apps/web/.next/static ./apps/web/.next/static
COPY --from=builder --chown=collhive:collhive /repo/apps/web/public ./apps/web/public

ENV NODE_ENV=production \
    PORT=3001 \
    HOSTNAME=0.0.0.0

USER collhive

EXPOSE 3001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD node -e "require('http').get('http://127.0.0.1:3001/login', r => process.exit(r.statusCode < 500 ? 0 : 1)).on('error', () => process.exit(1))"

CMD ["node", "apps/web/server.js"]
