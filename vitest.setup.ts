// Pin every test process's timezone to UTC, as early as
// possible in this file (before anything below constructs a `Date` or loads
// jsdom) — `vitest.shared.ts`'s `test.env: { TZ: "UTC" }` sets this in the
// worker's `process.env` at fork time, but a `forks`-pool worker still
// inherits whatever `TZ` the launching shell had at that point for any
// `Date` local-time call made before `setupFiles` runs; this explicit
// assignment is the belt to that config's suspenders and is what actually
// closes the bug empirically (verified: `TZ=Pacific/Honolulu npx vitest
// run ...` reproduced the failure with `test.env` alone,
// and stopped reproducing once this line was added). See
// `vitest.shared.ts`'s own comment for the bug class this closes
// (a component formatting a `Date` in the viewer's LOCAL time —
// `WorkforceRunningRow.tsx`/`RunDivider.tsx`/
// `AutomationRow.tsx` — renders a different wall-clock string per host
// timezone; a test asserting a literal formatted string silently assumed
// UTC).
process.env.TZ = "UTC";

import { beforeEach } from "vitest";
import "@testing-library/jest-dom";

// ── Network guard ────────────────────────────────────────────────────
//
// Blocks any REAL outbound `fetch` in tests. Background: packages/api-client's
// http.ts used to bind `globalThis.fetch` at module-import time, so a test that
// swapped `globalThis.fetch` for a mock in `beforeEach` (the documented sociable
// -test seam) silently missed its own mock — the request went out over the real
// network and, in a dev sandbox, could hit a live backend on localhost:8000
// instead of the test's fixture. That transport bug is fixed (live
// per-call lookup), but the failure mode it enabled — a test passing only
// because a real server answered — can recur any time a test forgets to mock
// fetch, or mocks the wrong URL. This guard makes that failure loud instead of
// silent: any fetch call that isn't intercepted by a test's own mock throws
// immediately, naming the URL, instead of quietly hitting the network.
//
// Only `data:`/`blob:` URLs are allowed through (non-network, legitimate to
// execute for real). Everything else — absolute http(s)/ws(s) *and* relative
// paths (which resolve against the jsdom origin, i.e. exactly the real-backend
// case) — throws.
//
// WebSocket is deliberately NOT guarded here: many sociable tests replace the
// global WebSocket constructor with a controllable fake
// (`globalThis.WebSocket = FakeWebSocket`), which is the documented seam for
// that transport and needs no help from this guard.
const realFetch: typeof fetch | undefined = globalThis.fetch;

function urlOf(input: Parameters<typeof fetch>[0]): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  return (input as Request).url;
}

function guardedFetch(...args: Parameters<typeof fetch>): ReturnType<typeof fetch> {
  const url = urlOf(args[0]);
  if (/^(data|blob):/i.test(url)) {
    if (!realFetch) throw new Error(`No real fetch available to serve ${url}`);
    return realFetch(...args);
  }
  throw new Error(
    `Real network fetch to ${url} blocked in tests — mock it. ` +
      `Stub \`fetch\`/\`globalThis.fetch\` at the seam (e.g. vi.stubGlobal("fetch", ...) ` +
      `or a custom Transport) rather than letting the request reach the network.`
  );
}

// Install eagerly (module scope — runs once per test file, before that file's
// own top-level code, including any `vi.hoisted` fetch stub, executes) so the
// throwing guard is the baseline the very first time anything calls fetch.
globalThis.fetch = guardedFetch as typeof fetch;

// Re-assert before every test in case something upstream (e.g. a package
// config that turns on `unstubGlobals`/`restoreMocks`) reset `globalThis.fetch`
// back to the untouched real implementation between tests. This intentionally
// does NOT run unconditionally: a test file that installs its own long-lived
// mock once (via `vi.hoisted(() => vi.stubGlobal("fetch", ...))`) and only
// `mockReset()`s it per test must keep working — reinstalling the guard here
// only when `fetch` is back to the pristine real reference leaves that pattern
// untouched.
beforeEach(() => {
  if (globalThis.fetch === realFetch) {
    globalThis.fetch = guardedFetch as typeof fetch;
  }
});
