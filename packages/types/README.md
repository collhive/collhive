# @collhive/types

TypeScript types for everything crossing the backend boundary, plus the few hand-authored types that have no backend counterpart.

## Position in the graph

Depends on: **nothing.** It is the root of the JS dependency graph — every other package and app resolves back to it.

Consumed by: `@collhive/api-client`, `@collhive/chat-core`, `@collhive/chat-ui`, and all four apps.

## What's inside

- **`generated/`** — TypeScript generated from the backend's OpenAPI schema. **Never hand-edit these files.** They are overwritten by `turbo run codegen`, so an edit both diverges from the backend *and* breaks the CI gate (`turbo run codegen && git diff --exit-code`).
- **`schema/openapi.json`** — the exported OpenAPI document the generation reads from. Also generated.
- **`index.ts`** — re-exports everything generated, then adds the hand-authored types: the `AgentAction` discriminated union and other shapes that exist only on the client.

## The one-directional rule

Types flow **Pydantic → OpenAPI → TypeScript**, never the reverse. A new API type starts as a Pydantic model in `backend/`, then arrives here via codegen. If codegen can't run (no database available, say), note the gap rather than hand-writing the type into `generated/`.

## What does NOT belong here

Runtime code of any kind — this package ships types and nothing else. Anything with behaviour belongs in `api-client` (transport) or `chat-core` (logic).

## Build

No build step. `main` points straight at `./index.ts`; consumers compile it.
