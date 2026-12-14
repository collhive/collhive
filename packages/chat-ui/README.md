# @collhive/chat-ui

The shared **React (web) chat surface**: ~80 components plus the hooks and pure logic behind them, consumed by the web app (and by the desktop app when it returns, so the two shells stay in lockstep). Also home to the automation composer.

## Position in the graph

Depends on: `@collhive/chat-core`, `@collhive/api-client`, `@collhive/types`.

Consumed by: `@collhive/web` and `@collhive/admin` (the admin portal, which uses a subset).

## It is the façade for web consumers

Web apps import from **here**, not from `@collhive/chat-core` — this package re-exports the pieces they need (`PlatformAdapter` and friends via `adapter.tsx`, `localUserSettings.ts`, `newId`/`copyText`). Both re-export shims say so in their first line.

That is why `apps/web` declares no dependency on `chat-core` at all, and why `apps/admin` doesn't either. **Keep it that way**: adding a direct `chat-core` dependency to a web app would make it the only one reaching past the façade. `apps/mobile` bypasses this package, but only because React Native cannot use web components — it has no choice.

## What's inside

- **`components/`** — the chat screen, message bubbles, trace panel, conversation switcher, consent modals, and the `Automation*` composer family (Board + Canvas).
- **`hooks/`** — `useChatSession`, `useConversation(s)`, `useMessages`, `useTraceEvents`, `useMyTokens`.
- **Pure logic, deliberately separated from rendering** — `automationBoardLogic.ts`, `automationCanvasLayout.ts`, `useAutomationDraft.ts`. Path membership, insertion targets, fan-in eligibility and layout are pure functions with their own tests, several proven equivalent to the backend's Python across randomized probes. Defects clustered at the seams, not in these cores; keep new graph logic pure and tested here rather than inside a component.

## Conventions that are enforced

- **One React component per `.tsx`** — checked by `npm run lint:components` (there is no Biome rule for it).
- **Design tokens, never raw hex** — use the `var(--color-*)` tokens from `@collhive/brand`.
- **Sociable tests** — real collaborators; mock only true external seams (`fetch`, `WebSocket`, browser APIs, time).
- **Both shells inherit every change here.** A change that only makes sense in one shell belongs behind `PlatformAdapter`, not in a conditional.

## What does NOT belong here

Platform primitives and headless logic (put them in `chat-core`), and admin-portal-specific UI (that lives in `apps/admin`, which is hand-rolled Tailwind over `@collhive/brand` tokens — there is no shadcn/ui and no `@collhive/ui` in this repo).

## Build

No build step; `main` points at `./src/index.ts`. Consumers list it in `transpilePackages`.
