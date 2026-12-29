import { defineConfig, devices } from "@playwright/test";

/**
 * Browser-level e2e harness for the admin portal. Scoped to `apps/admin`. It runs in CI
 * as its own non-blocking workflow (`.github/workflows/e2e.yml`), and is NOT part of
 * `turbo test` or the pre-commit hooks (its typecheck, `npm run typecheck:e2e`, runs in CI's
 * `JS tests` job). Run it by hand:
 *
 *   npm run test:e2e --workspace apps/admin
 *
 * It drives a REAL backend and a REAL `next start` admin portal — this
 * config starts neither (see `globalSetup` below), because both need
 * state this harness's own tests depend on being stable across a whole
 * run (a live Postgres, dev-bypass auth) rather than spun up fresh per
 * run. See `docs/claude-roles/CLAUDE-CODER.md` "e2e (admin portal)" for the exact two
 * commands to start them and the env each needs.
 */

const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:3000";
const backendURL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

// Exposed so fixtures/specs that need to reach the backend directly (the
// REST-level test, the DB seeding helper) don't hardcode the default.
process.env.E2E_BACKEND_URL = backendURL;

export default defineConfig({
  testDir: "./e2e",
  // The backend is a single dev instance and tests create/delete their own
  // admin entities (roles, skills, servers, providers) — running specs in
  // parallel workers would race on shared state (e.g. two tests granting/
  // revoking the same dev-admin session). One worker, no parallel files.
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
