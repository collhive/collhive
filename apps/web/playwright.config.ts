import { defineConfig, devices } from "@playwright/test";

/**
 * Browser-level e2e harness for the employee chat shell. Mirrors `apps/admin/playwright.config.ts` (the admin
 * portal's harness) as closely as the two apps' auth models
 * allow — same one-worker/no-parallel-files posture, same `globalSetup`
 * reachability-first-fail-fast shape, same status: NOT wired into
 * `turbo test` or the pre-commit/pre-push hooks (beyond the `tsc-e2e`
 * typecheck-only gate — see `.pre-commit-config.yaml`); it runs in CI as its own
 * non-blocking workflow (`.github/workflows/e2e.yml`). Run it by hand:
 *
 *   npm run test:e2e --workspace apps/web
 *   (or: npm run test:e2e:web   — root alias)
 *
 * It drives a REAL backend and a REAL `next start` employee web app — this
 * config starts neither (see `globalSetup` below). See `docs/claude-roles/CLAUDE-CODER.md`
 * "e2e (web)" for the exact commands to start them and the env each
 * needs, including the dedicated `collhive_e2e_chat` database (never
 * `collhive_e2e` — that's the admin harness's own database) and the mock LLM
 * provider wiring shared with `apps/admin`'s harness.
 */

const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:3001";
const backendURL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

// Exposed so fixtures/specs that need to reach the backend directly (REST
// seeding via the api-client) don't hardcode the default.
process.env.E2E_BACKEND_URL = backendURL;

// This harness's own dedicated database — distinct from the admin
// harness's `collhive_e2e` default (`apps/admin/e2e/fixtures/db.ts`'s
// `E2E_DB`), which this file's fixtures reuse by IMPORT, not copy. Set
// here, at config-module load time, so it's already in `process.env` by
// the time `globalTeardown.ts` (and any fixture that imports the shared
// `psql`/`E2E_DB` helper) is loaded and evaluates `db.ts`'s top-level
// `export const E2E_DB = process.env.E2E_DATABASE ?? "collhive_e2e"` —
// mirrors how `E2E_BACKEND_URL` is exposed above (same ordering reasoning:
// a Playwright config module's own top-level code always runs before it
// dynamically loads `globalSetup`/`globalTeardown`/spec files).
//
// This `??` only supplies "collhive_e2e_chat" when `E2E_DATABASE` is UNSET in
// the inherited environment — it does not, and cannot, override an
// explicit value the caller already set (NOTE). The "this
// harness never touches collhive_e2e" guarantee documented throughout this
// harness (here, globalTeardown.ts, docs/claude-roles/CLAUDE-CODER.md) holds precisely
// because `E2E_DATABASE` is left unset when running this harness normally
// — an explicit `E2E_DATABASE=collhive_e2e` in the calling shell would defeat
// it, which is why the documented commands never set that var.
process.env.E2E_DATABASE = process.env.E2E_DATABASE ?? "collhive_e2e_chat";

export default defineConfig({
  testDir: "./e2e",
  // The backend is a single dev instance and tests create/delete their own
  // entities (skill groups, skills, local MCP servers, RBAC grants) against
  // the SAME fixed dev-admin identity used throughout — running specs in
  // parallel workers would race on shared state (e.g. two tests both
  // resetting the dev-admin's conversation history). One worker, no
  // parallel files — same posture as the admin harness.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  // A committed test.only must fail the CI run, not silently skip the rest.
  forbidOnly: !!process.env.CI,
  // CI adds the HTML report (uploaded with the traces when a run fails).
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : [["list"]],
  globalSetup: require.resolve("./e2e/globalSetup.ts"),
  globalTeardown: require.resolve("./e2e/globalTeardown.ts"),
  use: {
    baseURL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "off",
    // A click or fill on an element that never appears fails in seconds with
    // its locator, instead of running into the whole test's timeout. It also
    // caps locator.waitFor, waitForSelector, waitForFunction, waitForResponse
    // and waitForEvent, so a wait that can take longer on a cold runner passes
    // its own timeout.
    actionTimeout: 15_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
