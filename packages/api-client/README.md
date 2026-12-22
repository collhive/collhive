# @collhive/api-client

Typed transport to the CollHive backend: HTTP wrappers, the chat and admin-agent WebSocket clients, and the per-domain call surfaces (conversations, automations, automation blocks, chat policy, local MCP, tokens…).

## Position in the graph

Depends on: `@collhive/types`.

Consumed by: `@collhive/chat-core`, `@collhive/chat-ui`, and the apps directly (`admin`; `web` reaches it transitively through `chat-ui`). The parked desktop and mobile apps import it directly too.

## What's inside

- **`http.ts`** — the fetch wrapper: base URL, auth header vs cookie+CSRF, error mapping. Every REST call goes through it.
- **`chat.ts`, `agent-ws.ts`** — the WebSocket clients for employee chat (`/ws/chat`) and the Studio Assistant (`/ws/admin/agent`). The assistant's socket also carries the ids of files attached to a prompt (`sendPrompt(..., {fileIds})`) and a `file` frame for each file a tool produced; the files themselves go over `admin.uploadAdminAgentFile` / `downloadAdminAgentFile` / `discardAdminAgentFile`.
- **Per-domain modules** — one file per admin/user API area, each exporting typed functions over `http.ts`.

Auth is injected by the consumer via `ClientConfig` (a bearer token getter, or `getCsrfToken` for the cookie-based web path). This package never decides *how* the caller is authenticated.

## ⚠️ This is the one package with a build step

`main` points at `./dist/index.cjs`, not at source. `tsup` emits **dual ESM + CJS** output plus declarations, because the package targets consumers that are not bundlers and cannot eat TypeScript. Every other package here ships `src/` directly.

Two consequences worth knowing:

1. **Build order matters.** `api-client` must be built before any app that consumes it — which is why the Dockerfiles run `npm run build --workspace=@collhive/api-client` before building the web apps.
2. **The CJS half may be vestigial.** As of 2026-08-21 no current non-bundler consumer could be found (Electron's main process imports `@collhive/brand/colors`, not this). If that stays true, this package could ship source like its siblings and the build-order constraint would disappear. Verify before removing.

## What does NOT belong here

UI, React, or state. This is transport only — no hooks, no components. Chat *behaviour* (turn state, streaming assembly, reconnect) lives in `@collhive/chat-core`.
