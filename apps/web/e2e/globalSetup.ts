import { readFileSync } from "node:fs";
import path from "node:path";
import type { TenantConfigPatch } from "@collhive/types";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import {
  checkDatabase,
  checkSchema,
  DEFAULT_SIGNING_KEY,
  E2E_DB,
} from "../../admin/e2e/fixtures/db";

/**
 * One-line, make-target-aware suffix appended to every early-failure
 * message this file throws (db missing, backend/app unreachable) — same
 * wording as `apps/admin/e2e/globalSetup.ts`'s own constant, so whichever of
 * the two harnesses fails first, the fix is the same one sentence instead
 * of a wall of psql/asyncpg/connection errors from three different layers
 * (issue: "make-e2e-up").
 */
const RUN_MAKE_E2E_UP = "Run `make e2e-up` first (or `make e2e` to run the suite end-to-end).";

/**
 * Prints one message and exits — deliberately NOT `throw`. See
 * `apps/admin/e2e/globalSetup.ts`'s own `fail` for why: a thrown Error out of
 * `globalSetup` still gets Playwright's own "Error: ...\n    at ..."
 * wrapper and a code-frame excerpt, which reads as a stack trace even
 * though it's only ever ours.
 */
function fail(message: string): never {
  console.error(message);
  process.exit(1);
}

/**
 * Fails the whole run fast, with the two commands to fix it, instead of
 * letting every spec time out one at a time against a server that was
 * never started — same reasoning as `apps/admin/e2e/globalSetup.ts`
 *which this function is copied from verbatim (it has no
 * web-app-specific content — see that file's own docstring for why this
 * one small helper is duplicated rather than imported: it's used with two
 * different `label`/`startCommand` pairs and importing it would still need
 * two call sites, so there's nothing to share beyond the body itself).
 */
async function checkReachable(url: string, label: string, startCommand: string): Promise<void> {
  let res: Response;
  try {
    res = await fetch(url, { signal: AbortSignal.timeout(3000) });
  } catch (err) {
    fail(
      `\n\ne2e harness (web): ${label} is not reachable at ${url}.\n${RUN_MAKE_E2E_UP}\n\n` +
        `To start it by hand instead:\n\n  ${startCommand}\n\n` +
        `(underlying error: ${err instanceof Error ? err.message : String(err)})\n`
    );
  }
  if (!res.ok) {
    fail(
      `\n\ne2e harness (web): ${label} responded with HTTP ${res.status} at ${url} ` +
        `(expected a 2xx).\n${RUN_MAKE_E2E_UP}\n\n` +
        `To start it by hand instead:\n\n  ${startCommand}\n\n`
    );
  }
}

/**
 * Fails fast, before any HTTP probe,
 * when the e2e database doesn't exist OR exists but was never migrated —
 * see `checkDatabase`/`checkSchema`'s own docstrings in
 * `apps/admin/e2e/fixtures/db.ts` (imported/reused here, same as `psql`/
 * `E2E_DB` elsewhere in this harness) for why these need to be direct
 * `psql` checks rather than inferred from a downstream connection failure,
 * and why a `psql`/Postgres-level ERROR is reported differently than a
 * confirmed-absent database/schema.
 */
function checkDatabaseReady(dbName: string): void {
  const dbResult = checkDatabase(dbName);
  if (dbResult.status === "error") {
    fail(
      `\n\ne2e harness (web): could not check whether the e2e database "${dbName}" exists ` +
        `-- is Postgres running, and is \`psql\` on PATH?\n` +
        `(underlying error: ${dbResult.message})\n\n`
    );
  }
  if (dbResult.status === "not_found") {
    fail(
      `\n\ne2e harness (web): the e2e database "${dbName}" does not exist.\n${RUN_MAKE_E2E_UP}\n\n`
    );
  }

  const schemaResult = checkSchema(dbName);
  if (schemaResult.status === "error") {
    fail(
      `\n\ne2e harness (web): could not check whether the e2e database "${dbName}" is migrated.\n` +
        `(underlying error: ${schemaResult.message})\n\n`
    );
  }
  if (schemaResult.status === "not_found") {
    fail(
      `\n\ne2e harness (web): the e2e database "${dbName}" exists but has no tables (never migrated).\n` +
        `${RUN_MAKE_E2E_UP}\n` +
        "(it always runs `alembic upgrade head`, including against an already-existing database.)\n\n"
    );
  }
}

/**
 * Fails fast on a real trap this harness's own first live run walked into:
 * `next.config.ts`'s `rewrites()` (both `apps/web` and `apps/admin` use
 * the identical shape) reads `process.env.BACKEND_URL` when Next CALLS that
 * function to build `.next/routes-manifest.json` — which happens during
 * `next build`, not `next start`. `next start` reads the already-built
 * manifest verbatim; it does NOT re-invoke `rewrites()`. So a build run
 * WITHOUT `BACKEND_URL` set bakes in the function's own fallback default
 * (`http://localhost:8000`) permanently, and a later `next start
 * BACKEND_URL=<something else>` has no effect at all — every `/api/*` and
 * `/ws/*` request the browser makes keeps going to the BUILD-time backend,
 * silently, with no error (confirmed empirically: verified by inspecting
 * `.next/routes-manifest.json`'s `rewrites.afterFiles[].destination` before
 * and after rebuilding with a different `BACKEND_URL`). Whether this bites
 * depends entirely on whether the build-time default happens to match the
 * backend actually running — true for the default `:8000` port used
 * throughout this harness's own docs, which is exactly why it's easy to
 * never notice.
 *
 * Reads THIS WORKTREE's own local `apps/web/.next/routes-manifest.json`
 * (relative to this config file) and compares its baked `/api/:path*` AND
 * `/ws/:path*` rewrite destinations against `backendURL` — the same
 * "fail here, not three specs later as a confusing timeout" posture as
 * `checkReachable`/`checkSigningKeyMatches` above.
 *
 * Best-effort, not a proof: this reads the manifest
 * FILE ON DISK in this checkout, and simply ASSUMES it's the one the server
 * actually answering `baseURL` was built from — there is no way from here
 * to ask a running `next start` process which manifest it loaded. If
 * `baseURL` is actually served by a different worktree, a stale build, or a
 * process started against a different `.next` directory entirely, this
 * check reads the wrong file and silently doesn't catch a real mismatch.
 * It catches the common, self-inflicted case (rebuild-forgot-BACKEND_URL in
 * THIS checkout) — nothing more is claimed.
 */
function checkRewriteMatchesBackend(backendURL: string, baseURL: string): void {
  const manifestPath = path.join(__dirname, "..", ".next", "routes-manifest.json");
  let manifest: { rewrites?: { afterFiles?: { source?: string; destination?: string }[] } };
  try {
    manifest = JSON.parse(readFileSync(manifestPath, "utf-8"));
  } catch (err) {
    // Not fatal — an older/newer Next.js could shape this file differently,
    // and this check is a best-effort landmine-avoidance, not a hard
    // requirement of the harness. Warn and move on.
    console.warn(
      `e2e harness (web): could not read ${manifestPath} to verify the built app's ` +
        `backend rewrite target (${err instanceof Error ? err.message : String(err)}) — skipping this check.`
    );
    return;
  }
  const afterFiles = manifest.rewrites?.afterFiles ?? [];
  const backendOrigin = new URL(backendURL).origin;
  for (const rewriteSource of ["/api/:path*", "/ws/:path*"]) {
    const rewrite = afterFiles.find((r) => r.source === rewriteSource);
    if (!rewrite?.destination) continue;
    // Exact-origin comparison, not a string-prefix check — a prefix check on `backendURL` false-negatives on e.g.
    // `:800` vs `:8000` (one is a prefix of the other's string form but a
    // different port/origin) and would false-positive the other direction
    // on an incidental path-prefix match. `new URL(...).origin` normalizes
    // both sides (scheme + host + port only) before comparing.
    let destinationOrigin: string;
    try {
      destinationOrigin = new URL(rewrite.destination).origin;
    } catch {
      // The destination template still has an unsubstituted `:path*`
      // segment appended, but the origin portion (scheme/host/port) is
      // always a complete, parseable URL prefix — WHATWG URL parsing
      // succeeds here in practice. Fall back to skipping this rewrite
      // rather than crashing globalSetup over a best-effort check.
      continue;
    }
    if (destinationOrigin !== backendOrigin) {
      throw new Error(
        "\n\ne2e harness (web): the running web app was BUILT with a different " +
          `BACKEND_URL than this run is using (rewrite: ${rewriteSource}).\n` +
          `  built with:  ${destinationOrigin}\n` +
          `  this run:    ${backendOrigin} (E2E_BACKEND_URL, or its default)\n\n` +
          "Next.js bakes next.config.ts's rewrites() destination into " +
          ".next/routes-manifest.json at BUILD time, not start time -- `next start " +
          "BACKEND_URL=...` alone does NOT change where the browser's /api and /ws " +
          "requests go. Rebuild with the same BACKEND_URL you're starting it with:\n\n" +
          `  cd apps/web && BACKEND_URL=${backendURL} npx next build --webpack && ` +
          `BACKEND_URL=${backendURL} npx next start -p ${new URL(baseURL).port || "3001"}\n`
      );
    }
  }
}

export default async function globalSetup(): Promise<void> {
  const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:3001";
  const backendURL = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

  checkDatabaseReady(E2E_DB);

  // These strings used to hardcode `collhive_e2e_chat`/
  // :8000/:3001 (wrong the moment E2E_DATABASE/E2E_BACKEND_URL/E2E_BASE_URL
  // are overridden) and a dead `WEB_SESSION_SIGNING_KEY` literal no code in
  // this tree actually signs with -- `make e2e-up` starts ONE shared
  // backend for both harnesses using `fixtures/db.ts`'s `DEFAULT_SIGNING_KEY`
  // (the admin harness's own literal), never the "-chat-" one this message
  // used to suggest. Interpolate the RUN's actual values instead, and drop
  // the `MESSAGE_ENCRYPTION_KEY=<32-byte-hex>` placeholder docs/claude-roles/CLAUDE-CODER.md
  // already dropped elsewhere for the same reason.
  const backendPort = new URL(backendURL).port || "8000";
  const chatPort = new URL(baseURL).port || "3001";
  await checkReachable(
    `${backendURL}/api/tenant/config`,
    "the backend",
    `DATABASE_URL=postgresql+asyncpg:///${E2E_DB} DEV_AUTH_BYPASS=true ` +
      `PUBLIC_URL=${backendURL} ENVIRONMENT=dev ` +
      "PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod " +
      `WEB_SESSION_SIGNING_KEY=${DEFAULT_SIGNING_KEY} ` +
      `uvicorn backend.main:app --port ${backendPort}   (see docs/claude-roles/CLAUDE-CODER.md's e2e (web) ` +
      "section for the full env list -- MESSAGE_ENCRYPTION_KEY is intentionally omitted, " +
      "the dev default applies)"
  );
  await checkReachable(
    baseURL,
    "the employee web app",
    `cd apps/web && BACKEND_URL=${backendURL} npx next build --webpack && ` +
      `BACKEND_URL=${backendURL} npx next start -p ${chatPort}   (leave NEXT_PUBLIC_BACKEND_URL ` +
      "UNSET — the client must reach the backend through the app's own /api and /ws " +
      "rewrites, same-origin, not directly; see docs/claude-roles/CLAUDE-CODER.md's e2e (web) " +
      "section for why BACKEND_URL has to be set at BUILD time too, not just start)"
  );
  checkRewriteMatchesBackend(backendURL, baseURL);

  // The backend must actually be running with dev-bypass on — the harness's
  // only login path is the dev-admin button on /login (never a real IdP;
  // same posture as the admin harness).
  const config = await (await fetch(`${backendURL}/api/tenant/config`)).json();
  if (!config.dev_auth_enabled) {
    throw new Error(
      "\n\ne2e harness (web): the backend at " +
        backendURL +
        " has DEV_AUTH_BYPASS off (dev_auth_enabled=false).\n" +
        "This harness logs in via the dev-admin bypass only — restart the backend with " +
        "DEV_AUTH_BYPASS=true.\n"
    );
  }

  // --- one-time, persistent config for this harness's dedicated database ---
  //
  // Two `tenant_config` fields the employee web app's login/trace-streaming path
  // depends on, that nothing sets by default:
  //
  //   - `frontend_url`: `GET /api/auth/web/dev-login` (the dev-admin login
  //     button's target — `backend/api/auth_web.py::dev_login`) redirects
  //     the browser to `{frontend_url}/` after minting the session cookie.
  //     Unset, it falls back to `public_url` (the BACKEND's own origin,
  //     :8000) — the browser would land on the backend, not the web
  //     app, and every spec's login would silently break. Idempotent: only
  //     patched when it doesn't already match `baseURL`, so re-running
  //     globalSetup against an already-configured database is a no-op.
  //   - `detailed_view_mode`: `locked_on` makes `backend/api/chat.py`'s
  //     `_should_stream` return True unconditionally (see that function),
  //     independent of whatever the client's own detailed-view toggle
  //     happens to be — trace_event frames (incl. `group_routed`, which
  //     every spec in this harness needs to read off the wire) would
  //     otherwise depend on `useChatEngine` state that this harness has no
  //     reason to fight with. This is deliberately set ONCE, harness-wide,
  //     here — not per-spec — because every spec added to this harness
  //     needs it; per-spec fixtures restore what's genuinely per-spec
  //     (the mock LLM's `system_config` fields, RBAC grants, ...).
  //
  // Both are permanent for this dedicated `collhive_e2e_chat` database (never
  // restored) — same posture as the admin harness's `dev_auth_enabled`
  // check above: a fact about the environment this harness runs in, not
  // per-test state.
  const client = adminApiClient();
  const tenantConfig = await client.admin.getTenantConfig();
  const patch: TenantConfigPatch = {};
  if (tenantConfig.frontend_url !== baseURL) patch.frontend_url = baseURL;
  if (tenantConfig.detailed_view_mode !== "locked_on") patch.detailed_view_mode = "locked_on";
  if (Object.keys(patch).length > 0) {
    await client.admin.patchTenantConfig(patch);
  }
}
