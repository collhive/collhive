/**
 * Shared vitest config base — import and extend in each package's vitest.config.ts.
 *
 * Usage (node environment, no DOM):
 *   import { nodeConfig } from "../../vitest.shared";
 *   export default nodeConfig;
 *
 * Usage (jsdom environment, React components):
 *   import { jsdomConfig } from "../../vitest.shared";
 *   export default jsdomConfig;
 */

import os from "node:os";
import { defineConfig } from "vitest/config";

// Shared vitest worker bound.
//
// Each package's vitest defaults to ~one worker fork per CPU core. Under
// `turbo run test` several package `test` tasks run *concurrently*, so total
// workers = (packages in parallel) × (cores). On a small runner (4 cores) that
// reached ~40 processes, starving the event loop for seconds — which surfaced
// as spurious `waitFor` timeouts and `[vitest-pool]: Timeout waiting for worker
// to respond` failures on tests that pass reliably in isolation.
//
// Capping each package to ~half the cores, combined with `--concurrency=2` on
// `turbo run test` (root `test` script + Makefile route through it), keeps peak
// workers ≈ CPU count (2 packages × cores/2) instead of packages × cores.
// Expressed relative to the host core count — do NOT hardcode a number, so it
// stays correct on any runner. Spread into each package's `test` config.
//
// Override via VITEST_MAX_FORKS (a positive integer) to tune this on a
// bigger/smaller box — e.g. raise it on a many-core CI runner for speed.
// Unset, non-integer, or non-positive values fall back to the default above
// rather than crashing.
//
// ⚠️ Found while chasing an order-dependent flake in @collhive/admin: this cap silently STOPPED APPLYING under Vitest 4.
// The old config shape (`poolOptions: { forks: { minForks, maxForks } }`)
// is deprecated — Vitest 4 flattened it to top-level `maxWorkers` (there is
// no `minWorkers` any more; `--help` confirms only `--maxWorkers` exists)
// — and Vitest does NOT map the old nested shape forward: it just prints
// "DEPRECATED `test.poolOptions` was removed in Vitest 4" and ignores the
// value entirely, silently falling back to its own default worker count
// (effectively uncapped, up to the full core count). So every package
// using this shared config has been running with NO cap since whenever the
// repo's vitest dependency crossed into v4 — exactly the oversubscription
// this file exists to prevent, just quietly disabled rather than removed.
// `waitFor`/`findBy`-heavy tests (real timers, real async React updates)
// are the ones that show it: under genuine host contention (this sandbox
// runs multiple agents concurrently; a busy neighbor is exactly the
// "40-processes-starving-the-event-loop" scenario the original fix
// targeted), an uncapped worker count makes it measurably worse. Migrated
// to the current key below; if a future Vitest major renames this again,
// `npx vitest --help | grep -i worker` is the fast way to check whether a
// config key you're relying on still does anything.
const defaultMaxForks = Math.max(1, Math.floor(os.availableParallelism() / 2));
const envMaxForks = Number(process.env.VITEST_MAX_FORKS);
const maxForks = Number.isInteger(envMaxForks) && envMaxForks > 0 ? envMaxForks : defaultMaxForks;

export const sharedPoolOptions = {
  pool: "forks" as const,
  maxWorkers: maxForks,
};

// Per-test budget for the jsdom component suites. Vitest's 5 s
// default is calibrated for an idle machine: the sociable ChatScreen /
// Automations tests render the whole real tree and drive it with userEvent,
// taking 0.5-1.5 s alone but 5x+ that when the pre-push hook runs turbo's
// packages next to the backend suite and other agents' work. The slow ones
// differed on every run (4 different files in 4 runs under load), so this is
// a budget problem, not one bad test. 20 s still fails a genuine hang in
// well under a minute; assertion-level waits keep their own (1 s) defaults.
export const COMPONENT_TEST_TIMEOUT_MS = 20_000;

// Pin the whole suite's timezone to UTC, closing this
// bug class repo-wide rather than per-file. A component that formats a
// `Date` in the viewer's LOCAL time (by design — `WorkforceRunningRow.tsx`,
// `RunDivider.tsx`, `AutomationRow.tsx`) renders a
// DIFFERENT wall-clock string depending on the host's timezone; a test
// asserting a literal formatted string (or constructing an ISO timestamp
// and expecting it to fall on a particular local date) silently assumed
// the machine's own zone. Two of the former `ConversationsSidebar.
// workforceRunningAndDeliveries.test.tsx`'s (Deliveries) date-literal assertions broke
// under `TZ=Pacific/Honolulu` (UTC-10) even after an earlier fix pinned the
// clock-time assertion to the same formatter — the weekday/day/month
// literals ("Mon 24 Aug"/"Mon 17 Aug") shift a calendar day westward of
// UTC. Fixing every such literal one at a time is the wrong shape for a
// bug that keeps recurring across files; UTC is a fixed, unambiguous
// reference every contributor's machine and CI both already default their
// literals against (every existing ISO fixture in this suite is authored
// in UTC, e.g. "2026-08-24T09:00:00Z").
const common = {
  setupFiles: ["../../vitest.setup.ts"],
  globals: true,
  include: ["src/**/*.{test,spec}.{ts,tsx}", "__tests__/**/*.{test,spec}.{ts,tsx}"],
  env: { TZ: "UTC" },
  ...sharedPoolOptions,
};

export const nodeConfig = defineConfig({
  test: {
    ...common,
    environment: "node",
  },
});

export const jsdomConfig = defineConfig({
  test: {
    ...common,
    testTimeout: COMPONENT_TEST_TIMEOUT_MS,
    environment: "jsdom",
  },
});
