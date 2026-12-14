import {
  checkDatabase,
  checkSchema,
  DEFAULT_SIGNING_KEY,
  E2E_DB,
  seedEmployeeSession,
} from "./fixtures/db";

/**
 * One-line, make-target-aware suffix appended to every early-failure
 * message this file throws (db missing, backend/portal unreachable) — so
 * whichever of the three fires, the fix is the same one sentence instead
 * of a wall of psql/asyncpg/connection errors from three different layers
 * (issue: "make-e2e-up").
 */
const RUN_MAKE_E2E_UP = "Run `make e2e-up` first (or `make e2e` to run the suite end-to-end).";

/**
 * Prints one message and exits — deliberately NOT `throw`. A thrown Error
 * out of `globalSetup` is still reported by Playwright with its own
 * "Error: ...\n    at ..." wrapper and a short code-frame excerpt of this
 * file, which reads as a stack trace even though it's only ever ours; a
 * direct `process.exit(1)` after a plain `console.error` is the one way to
 * get exactly one message and nothing else out of this process (these
 * early-environment checks must fail with a single clear message, never a
 * wall of connection errors).
 */
function fail(message: string): never {
  console.error(message);
  process.exit(1);
}

/**
 * Fails the whole run fast, with the two commands to fix it, instead of
 * letting every spec time out one at a time against a server that was
 * never started (harness requirement).
 *
 * The old version accepted ANY response, including a 500 — `if (!res)`
 * was dead code (`fetch` either resolves with a `Response` or rejects, it
 * never resolves to a falsy value), so a server that was up but erroring
 * would pass this check and fail confusingly later. Check `res.ok` and name
 * the actual status in the failure message.
 */
async function checkReachable(url: string, label: string, startCommand: string): Promise<void> {
  let res: Response;
  try {
    res = await fetch(url, { signal: AbortSignal.timeout(3000) });
  } catch (err) {
    fail(
      `\n\ne2e harness: ${label} is not reachable at ${url}.\n${RUN_MAKE_E2E_UP}\n\n` +
        `To start it by hand instead:\n\n  ${startCommand}\n\n` +
        `(underlying error: ${err instanceof Error ? err.message : String(err)})\n`
    );
  }
  if (!res.ok) {
    fail(
      `\n\ne2e harness: ${label} responded with HTTP ${res.status} at ${url} (expected a 2xx).\n${RUN_MAKE_E2E_UP}\n\n` +
        `To start it by hand instead:\n\n  ${startCommand}\n\n`
    );
  }
}

/**
 * Fails fast, before any HTTP probe,
 * when the e2e database doesn't exist OR exists but was never migrated
 * (a bare `createdb`, e.g. from docs/claude-roles/CLAUDE-CODER.md's own manual recipe) —
 * both produce the exact wall of `relation "..." does not exist` errors
 * from psql-based fixtures and every `globalTeardown.ts` sweep step this
 * harness exists to eliminate. See `checkDatabase`/`checkSchema`'s own
 * docstrings in `fixtures/db.ts` for why these need to be direct `psql`
 * checks rather than inferred from a downstream connection failure, and
 * why a `psql`/Postgres-level ERROR (status "error") is reported
 * differently than a confirmed-absent database/schema (status
 * "not_found") — a stopped Postgres server or a missing `psql` binary is
 * not "the database does not exist", and pointing someone at `make
 * e2e-up` for that is actively misleading.
 */
function checkDatabaseReady(dbName: string): void {
  const dbResult = checkDatabase(dbName);
  if (dbResult.status === "error") {
    fail(
      `\n\ne2e harness: could not check whether the e2e database "${dbName}" exists ` +
        `-- is Postgres running, and is \`psql\` on PATH?\n` +
        `(underlying error: ${dbResult.message})\n\n`
    );
  }
  if (dbResult.status === "not_found") {
    fail(`\n\ne2e harness: the e2e database "${dbName}" does not exist.\n${RUN_MAKE_E2E_UP}\n\n`);
  }

  const schemaResult = checkSchema(dbName);
  if (schemaResult.status === "error") {
    fail(
      `\n\ne2e harness: could not check whether the e2e database "${dbName}" is migrated.\n` +
        `(underlying error: ${schemaResult.message})\n\n`
    );
  }
  if (schemaResult.status === "not_found") {
    fail(
      `\n\ne2e harness: the e2e database "${dbName}" exists but has no tables (never migrated).\n` +
        `${RUN_MAKE_E2E_UP}\n` +
        "(it always runs `alembic upgrade head`, including against an already-existing database.)\n\n"
    );
  }
}

/**
 * The documented start command (`WEB_SESSION_SIGNING_KEY=<any-fixed-value>`) yields a red suite whenever the
 * value chosen doesn't match `fixtures/db.ts`'s `DEFAULT_SIGNING_KEY` — the
 * literal `seedEmployeeSession` signs bearer tokens with unless
 * `E2E_WEB_SESSION_SIGNING_KEY` overrides it. A mismatch doesn't fail
 * cleanly: the backend returns `401 Invalid or expired token` for
 * `GET /api/skills`, which the skills spec then feeds into `.map()` on a
 * non-array error body, surfacing as `TypeError: listed.map is not a
 * function` — a confusing failure two layers removed from the real cause.
 *
 * This mints a real throwaway employee session the same way that spec does,
 * then calls the same authenticated endpoint, and fails fast naming the
 * exact literal to restart the backend with if it comes back 401.
 */
async function checkSigningKeyMatches(backendURL: string): Promise<void> {
  let employee: Awaited<ReturnType<typeof seedEmployeeSession>> | undefined;
  try {
    employee = await seedEmployeeSession();
    const res = await fetch(`${backendURL}/api/skills`, {
      headers: { Authorization: `Bearer ${employee.token}` },
    });
    if (res.status === 401) {
      throw new Error(
        "\n\ne2e harness: WEB_SESSION_SIGNING_KEY mismatch — the backend at " +
          backendURL +
          " rejected (401) a session token signed with the harness's key.\n" +
          `Start the backend with WEB_SESSION_SIGNING_KEY=${DEFAULT_SIGNING_KEY}\n` +
          "(the exact literal fixtures/db.ts falls back to), or set " +
          "E2E_WEB_SESSION_SIGNING_KEY to whatever value you started the backend with instead.\n"
      );
    }
    if (!res.ok) {
      throw new Error(
        `\n\ne2e harness: unexpected HTTP ${res.status} from ${backendURL}/api/skills ` +
          "during the WEB_SESSION_SIGNING_KEY check (expected 2xx or 401).\n"
      );
    }
  } finally {
    await employee?.cleanup().catch(() => {});
  }
}

export default async function globalSetup(): Promise<void> {
  const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:3000";
  const backendURL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";
  // admin-users.spec.ts drives a real browser context
  // against the employee web app's own /setup/{token} page, reading
  // E2E_WEB_URL directly (not through E2E_BASE_URL, which this file's own
  // checkReachable call below already spends on the admin portal). Without
  // this check, a dead/misconfigured E2E_WEB_URL surfaces 40+ seconds later
  // as that one spec's own 30s Playwright timeout, not a one-paragraph
  // diagnosis here alongside the backend/admin portal checks.
  const webURL = process.env.E2E_WEB_URL ?? "http://localhost:3001";

  checkDatabaseReady(E2E_DB);

  // These strings used to hardcode the harness's own
  // DEFAULTS (collhive_e2e, :8000, :3000) and a `MESSAGE_ENCRYPTION_KEY=
  // <32-byte-hex>` placeholder docs/claude-roles/CLAUDE-CODER.md had already dropped
  // elsewhere because copy-pasting it in literally bites —
  // but this is the copy an operator actually sees at the moment of
  // failure, and it was wrong whenever E2E_DATABASE/E2E_BACKEND_URL/
  // E2E_BASE_URL differ from the defaults (e.g. every concurrent run on
  // overridden ports). Interpolate the RUN's actual values instead, and
  // never suggest a key that breaks decryption the moment it's taken
  // literally.
  const backendPort = new URL(backendURL).port || "8000";
  const adminPort = new URL(baseURL).port || "3000";
  await checkReachable(
    `${backendURL}/api/tenant/config`,
    "the backend",
    `DATABASE_URL=postgresql+asyncpg:///${E2E_DB} DEV_AUTH_BYPASS=true PUBLIC_URL=${backendURL} ` +
      "ENVIRONMENT=dev PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod " +
      `WEB_SESSION_SIGNING_KEY=${DEFAULT_SIGNING_KEY} ` +
      `uvicorn backend.main:app --port ${backendPort}   (see docs/claude-roles/CLAUDE-CODER.md for the full env list -- ` +
      "MESSAGE_ENCRYPTION_KEY is intentionally omitted, the dev default applies)"
  );
  await checkReachable(
    baseURL,
    "the admin portal",
    // BACKEND_URL must be set on the BUILD step too, not just `next start`
    // -- next.config.ts bakes it into .next/routes-manifest.json at build
    // time (see e2e-up.sh's own comment on this); omitting it here was
    // exactly the trap this harness's docs otherwise warn about.
    `cd apps/admin && BACKEND_URL=${backendURL} npx next build --webpack && ` +
      `BACKEND_URL=${backendURL} npx next start -p ${adminPort}`
  );
  await checkReachable(
    webURL,
    "the employee web app",
    // Same build-time-BACKEND_URL trap as the admin portal above -- see
    // that call's own comment.
    `cd apps/web && BACKEND_URL=${backendURL} npx next build --webpack && ` +
      `BACKEND_URL=${backendURL} npx next start -p ${new URL(webURL).port || "3001"}`
  );

  // The backend must actually be running with dev-bypass on, not merely
  // reachable — every fixture logs in via the dev-admin button, and every
  // test that skips a UI login mints a bearer session bound to the SAME
  // signing key the backend is using (see fixtures/db.ts). A live backend
  // with bypass off would make every test fail one-by-one in a confusing
  // way; catch it here instead.
  const config = await (await fetch(`${backendURL}/api/tenant/config`)).json();
  if (!config.dev_auth_enabled) {
    throw new Error(
      "\n\ne2e harness: the backend at " +
        backendURL +
        " has DEV_AUTH_BYPASS off (dev_auth_enabled=false).\n" +
        "This harness logs in via the dev-admin bypass only — restart the backend with " +
        "DEV_AUTH_BYPASS=true.\n"
    );
  }

  await checkSigningKeyMatches(backendURL);
}
