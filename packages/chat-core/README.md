# @collhive/chat-core

The **platform-agnostic** half of the chat client: the headless chat engine, the `PlatformAdapter` seam, and the browser/runtime primitives that need guarding. React hooks and plain functions — nothing that imports `react-dom`, so React Native can consume it. (The one `.tsx` here is `adapter.tsx`, a context provider; that's fine — it renders no DOM.)

## Position in the graph

Depends on: `@collhive/api-client`, `@collhive/types`.

Consumed by: `@collhive/chat-ui` (which re-exports most of it — see below), and **directly** by the parked mobile app, because React Native cannot use `chat-ui`'s web components.

## What's inside

- **`useChatEngine.ts`** — the headless engine: turn state, streaming assembly, trace events, tool images, reconnect. The shells render it; they don't reimplement it.
- **`adapter.tsx`** — `PlatformAdapter`, the seam where the shells differ (auth token vs cookie, local MCP dispatch on the parked desktop app only, storage). New platform-specific behaviour goes behind this interface, not into a branch inside the engine.
- **`useConversation.ts` / `useConversations.ts`** — conversation list and history hooks.
- **Platform primitives** — `id.ts` (`newId`), `clipboard.ts` (`copyText`), `localUserSettings.ts`, `imageAttachmentLimits.ts`.

## The platform-primitive rule

Any browser API with an **environment precondition** gets exactly one wrapper here, and app code calls the wrapper — never the raw API. There are two live preconditions:

- **React Native / Hermes** has no Web Crypto global at all.
- **Non-secure contexts** (plain HTTP on a non-localhost host, a mode `DEPLOYMENT.md` supports for internal deployments) hide `crypto.randomUUID`, `crypto.subtle`, and `navigator.clipboard`.

This is not hypothetical: in August 2026 bare `crypto.randomUUID()` and `navigator.clipboard` calls in the admin portal broke it entirely over plain HTTP, while the employee web app survived only because it went through this package. `newId()` always returns a valid RFC-4122 v4 UUID (the composer sends these to `UUID`-typed API fields, so the fallback cannot be an arbitrary string).

When wrapping such an API, call it as a **method on its receiver** — `crypto.randomUUID?.()`, not `const f = crypto.randomUUID; f()`. Web Crypto methods are receiver-bound and a detached call throws.

## What does NOT belong here

UI components, or anything importing `react-dom` — that breaks the React Native consumer. Those go in `@collhive/chat-ui`.

## Build

No build step; `main` points at `./src/index.ts`.
