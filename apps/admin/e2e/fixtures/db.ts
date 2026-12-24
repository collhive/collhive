import { execFileSync } from "node:child_process";
import { createHash, createHmac, randomUUID } from "node:crypto";

/**
 * Direct-SQL seeding for the ONE thing the admin REST API cannot do:
 * authenticate as an employee who isn't the single dev-bypass user. The
 * admin API can create a LOCAL user, but signing in as one needs its setup
 * link and password; dev-bypass mints exactly one fixed admin identity
 * (`backend/auth/dev.py`).
 *
 * So for tests that need to authenticate as a plain employee (`role =
 * 'user'`), not the dev admin, this inserts a `users` row directly
 * and mints a bearer session token the same way
 * `backend/auth/session.py::build_bearer_token` does: `{session_id}.
 * {hmac_sha256(session_id, WEB_SESSION_SIGNING_KEY)}`. The signing key here
 * MUST match the backend's `WEB_SESSION_SIGNING_KEY` env var — see
 * `docs/claude-roles/CLAUDE-CODER.md` "e2e (admin portal)" for the exact value the harness
 * expects the backend to be started with.
 *
 * Uses `psql` directly (no new npm dependency) against the e2e database —
 * it reaches Postgres through the standard PG* variables (a local socket
 * when unset, TCP with a password in CI).
 */

export const E2E_DB = process.env.E2E_DATABASE ?? "collhive_e2e";

/**
 * Discriminated result for `checkDatabase`/`checkSchema` below — a `psql` failure (Postgres down, `psql` missing/unreachable,
 * a permissions error) is a materially different problem than "connected
 * fine, no such row/table", and reporting both as a flat boolean made a
 * stopped Postgres server print the same "does not exist" message as an
 * actually-missing database, sending an operator to `make e2e-up` when the
 * real problem was that Postgres itself wasn't running.
 */
export type ProbeResult =
  | { status: "ok" }
  | { status: "not_found" }
  | { status: "error"; message: string };

/**
 * Fails fast — before any HTTP probe — when the e2e database itself
 * doesn't exist yet. This is the literal bug `make e2e-up` was written to
 * close: on a fresh machine, nothing had created or migrated the database,
 * and the failure an operator saw was either a raw `psql`/asyncpg
 * connection error several layers down (the backend crashing on startup)
 * or, once the backend was up against the wrong/missing database, a wall
 * of unrelated per-spec failures — never one sentence naming the fix.
 * `globalSetup.ts` in both harnesses calls this before `checkReachable` so
 * a missing database is diagnosed by name, not inferred from a connection
 * failure three layers away.
 *
 * Connects to the `postgres` maintenance database to query `pg_database`
 * — the same assumption `createdb`/`dropdb` already make about any normal
 * local Postgres install (a target database that doesn't exist yet is, by
 * definition, not something you can connect to directly to ask "do you
 * exist").
 */
export function checkDatabase(dbName: string): ProbeResult {
  try {
    const result = execFileSync(
      "psql",
      ["-d", "postgres", "-tAc", `SELECT 1 FROM pg_database WHERE datname = '${dbName}'`],
      { encoding: "utf-8" }
    ).trim();
    return result === "1" ? { status: "ok" } : { status: "not_found" };
  } catch (err) {
    return { status: "error", message: err instanceof Error ? err.message : String(err) };
  }
}

/** Boolean convenience wrapper over `checkDatabase` for callers (e.g. the
 * `globalTeardown.ts` sweep guards) that only need a skip/no-skip decision
 * and don't need to distinguish *why* — `checkDatabase`/`checkSchema` are
 * for the `globalSetup.ts` callers that report the difference to a human. */
export function databaseExists(dbName: string): boolean {
  return checkDatabase(dbName).status === "ok";
}

/**
 * A database that EXISTS but was never migrated (a bare
 * `createdb`, e.g. from docs/claude-roles/CLAUDE-CODER.md's own manual recipe) passed the
 * `databaseExists` check above and produced exactly the wall of `relation
 * "..." does not exist` errors — from the psql-based fixtures AND from
 * every `globalTeardown.ts` sweep step — this harness exists to eliminate.
 * `alembic_version` is the one table every migration leaves behind
 * (Alembic creates it before running migration 0001), so its presence is a
 * cheap, accurate "has `alembic upgrade head` ever run here" probe — it
 * doesn't confirm the schema is at HEAD, only that it isn't completely
 * empty, which is the failure mode actually seen (a fresh `createdb`, not
 * a partially-migrated one; `e2e-up.sh` always runs `alembic upgrade head`
 * unconditionally, so a database this harness itself brought up is always
 * fully current).
 */
export function checkSchema(dbName: string): ProbeResult {
  try {
    const result = execFileSync(
      "psql",
      ["-d", dbName, "-tAc", "SELECT to_regclass('public.alembic_version') IS NOT NULL"],
      { encoding: "utf-8" }
    ).trim();
    return result === "t" ? { status: "ok" } : { status: "not_found" };
  } catch (err) {
    return { status: "error", message: err instanceof Error ? err.message : String(err) };
  }
}

/** Boolean convenience wrapper over `checkSchema` — see `databaseExists`'s
 * own docstring for why this pairing exists (teardown guards vs. setup
 * checks). */
export function databaseIsMigrated(dbName: string): boolean {
  return checkSchema(dbName).status === "ok";
}

/**
 * The literal `WEB_SESSION_SIGNING_KEY` this harness assumes the backend was
 * started with (see `docs/claude-roles/CLAUDE-CODER.md` "e2e (admin portal)" — this is THE
 * value named there, not a placeholder). `globalSetup.ts` mints a throwaway
 * session with this same key and calls one authenticated endpoint before any
 * spec runs, so a mismatch fails fast there instead of surfacing as a
 * confusing 401 partway through a spec.
 */
export const DEFAULT_SIGNING_KEY = "e2e-dev-session-signing-key-not-for-production-use-only-local";
const SIGNING_KEY = process.env.E2E_WEB_SESSION_SIGNING_KEY ?? DEFAULT_SIGNING_KEY;

export function psql(sql: string): string {
  return execFileSync("psql", ["-d", E2E_DB, "-t", "-A", "-c", sql], {
    encoding: "utf-8",
  }).trim();
}

/**
 * Escapes a value for interpolation into a single-quoted SQL string
 * literal passed to `psql()` above — every `psql()` call in this fixture tree builds
 * its SQL by raw string interpolation (no parameter binding — `psql -c`
 * takes one plain SQL string, not a prepared statement), which is fine
 * for an id/timestamp/enum-shaped value but breaks the moment a
 * FREE-TEXT value (a display name, a description) contains an
 * apostrophe. Doubling the quote (`'` -> `''`) is the standard SQL
 * escape — apply this to any interpolated value that isn't already
 * known to be quote-free (a UUID, a fixed enum string, a `Date.now()`-
 * suffixed slug).
 */
export function sqlQuote(value: string): string {
  return value.replace(/'/g, "''");
}

function buildBearerToken(sessionId: string): string {
  const sig = createHmac("sha256", SIGNING_KEY).update(sessionId).digest("hex");
  return `${sessionId}.${sig}`;
}

/**
 * Creates a `users` row with `role` (default `'user'`, the
 * fixed admin|user enum) and a bearer `web_sessions` row for it, returning
 * a token the harness can pass as
 * `Authorization: Bearer <token>` and a `cleanup()` that removes both rows
 * (the session CASCADEs from the user, but delete both explicitly so
 * intent is legible here rather than relying on the FK).
 */
export async function seedEmployeeSession(
  role: "admin" | "user" = "user"
): Promise<{ userId: string; token: string; cleanup: () => Promise<void> }> {
  const userId = randomUUID();
  const sessionId = randomUUID();
  const email = `e2e-employee-${Date.now()}@collhive.local`;

  psql(
    `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
      `VALUES ('${userId}', '${email}', 'E2E Employee', 'e2e:${userId}', '${role}', true);`
  );
  // csrf_token has no DB-level default (only an ORM-level Python default —
  // `default=uuid.uuid4` runs in SQLAlchemy, not as a column DEFAULT), so a
  // raw INSERT must supply one explicitly even though bearer sessions never
  // check it (backend/auth/session.py: CSRF is cookie-only).
  psql(
    `INSERT INTO web_sessions (id, user_id, csrf_token, transport, absolute_expires_at) ` +
      `VALUES ('${sessionId}', '${userId}', '${randomUUID()}', 'bearer', now() + interval '1 hour');`
  );

  const token = buildBearerToken(sessionId);

  return {
    userId,
    token,
    async cleanup() {
      psql(`DELETE FROM web_sessions WHERE id = '${sessionId}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    },
  };
}

/**
 * Seeds a LOCAL admin account with an unused, unexpired
 * setup-link token, direct-SQL — there is no admin REST endpoint that
 * mints a bootstrap admin (that is deliberately a first-boot seed / CLI
 * concern, not something reachable through the API by design). Mirrors
 * `user_setup_tokens.token_hash`'s exact algorithm
 * (`sha256(raw_token).hexdigest()`, `backend/services/auth_local.py::
 * _hash_token`) so the raw token this returns is accepted by
 * `POST /api/auth/local/setup` (token in the BODY, not the URL)
 * exactly as a real bootstrap link would be.
 */
export async function seedLocalAdminSetupToken(
  options: { isBootstrapAdmin?: boolean } = {}
): Promise<{
  userId: string;
  email: string;
  token: string;
  cleanup: () => Promise<void>;
}> {
  const { isBootstrapAdmin = false } = options;
  const userId = randomUUID();
  const email = `e2e-local-admin-${Date.now()}@collhive.local`;
  const rawToken = randomUUID() + randomUUID();
  const tokenHash = createHash("sha256").update(rawToken).digest("hex");

  psql(
    `INSERT INTO users (id, email, display_name, role, auth_source, active, is_bootstrap_admin) ` +
      `VALUES ('${userId}', '${email}', 'E2E Local Admin', 'admin', 'local', true, ${isBootstrapAdmin});`
  );
  psql(
    `INSERT INTO user_setup_tokens (id, user_id, token_hash, expires_at) ` +
      `VALUES ('${randomUUID()}', '${userId}', '${tokenHash}', now() + interval '1 hour');`
  );

  return {
    userId,
    email,
    token: rawToken,
    async cleanup() {
      psql(`DELETE FROM user_setup_tokens WHERE user_id = '${userId}';`);
      psql(`DELETE FROM web_sessions WHERE user_id = '${userId}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    },
  };
}

/**
 * Direct-SQL seed for a single `audit_tool_calls` row (the Audit e2e needed a REAL row to click-and-
 * expand — there is no admin REST endpoint that writes one, by design;
 * `audit_tool_calls` is append-only and populated only by the real AI
 * dispatch path, backend/telemetry/writer.py). Mirrors
 * `seedEmployeeSession`'s own direct-SQL user pattern above. A
 * `skill_name`/`mcp_server`/`mcp_tool`/`status` of "success" is enough to
 * render every column `ToolCallsTab.tsx` draws and for its
 * `JSON.stringify(e, null, 2)` Event Details panel to have real content.
 */
export async function seedAuditToolCallEvent(): Promise<{
  id: string;
  skillName: string;
  cleanup: () => Promise<void>;
}> {
  const id = randomUUID();
  const userId = randomUUID();
  const email = `e2e-audit-user-${Date.now()}@collhive.local`;
  const skillName = `E2E Audit Skill ${Date.now()}`;

  psql(
    `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
      `VALUES ('${userId}', '${email}', 'E2E Audit User', 'e2e:${userId}', 'user', true);`
  );
  psql(
    `INSERT INTO audit_tool_calls ` +
      `(id, user_id, user_role, skill_group, skill_name, mcp_server, mcp_tool, arguments, response_summary, latency_ms, status) ` +
      `VALUES ('${id}', '${userId}', 'e2e-audit-role', 'E2E Audit Group', '${skillName}', ` +
      `'e2e-audit-mcp-server', 'e2e_audit_tool', '{"note": "e2e seeded"}'::jsonb, 'ok', 42, 'success');`
  );

  return {
    id,
    skillName,
    async cleanup() {
      psql(`DELETE FROM audit_tool_calls WHERE id = '${id}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    },
  };
}

/**
 * Direct-SQL seed for the tool-call search e2e: `newerCount`
 * recent rows calling `filler_<token>`, plus ONE row 20 days old calling
 * `needle_<token>` - older than the newest 100, so only a server-side search
 * can find it. `old` is a second row 45 days old (outside the default window).
 */
export async function seedAuditSearchRows(newerCount = 120): Promise<{
  token: string;
  needleTool: string;
  oldTool: string;
  cleanup: () => Promise<void>;
}> {
  const token = randomUUID().slice(0, 8);
  const userId = randomUUID();
  psql(
    `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
      `VALUES ('${userId}', 'e2e-search-${token}@collhive.local', 'E2E Search User', 'e2e:${userId}', 'user', true);`
  );
  psql(
    `INSERT INTO audit_tool_calls (id, user_id, user_role, mcp_tool, status, timestamp) ` +
      `SELECT gen_random_uuid(), '${userId}', 'user', 'filler_${token}', 'success', now() - (g || ' minutes')::interval ` +
      `FROM generate_series(1, ${newerCount}) g;`
  );
  psql(
    `INSERT INTO audit_tool_calls (id, user_id, user_role, mcp_tool, status, timestamp) VALUES ` +
      `(gen_random_uuid(), '${userId}', 'user', 'needle_${token}', 'error', now() - interval '20 days'), ` +
      `(gen_random_uuid(), '${userId}', 'user', 'ancient_${token}', 'success', now() - interval '45 days');`
  );
  return {
    token,
    needleTool: `needle_${token}`,
    oldTool: `ancient_${token}`,
    async cleanup() {
      psql(`DELETE FROM audit_tool_calls WHERE user_id = '${userId}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    },
  };
}

/**
 * One failed turn's audit row, as the failure path now writes it - the
 * persona, the tool and arguments, the tokens and cost, the error code / phase / type -
 * and two trace rows, so the Audit Log's Action cell and curated Event Details panel have
 * something real to read. `cleanup` removes the rows (the trace first: it references the
 * audit row).
 */
export async function seedFailedTurnRow(): Promise<{
  token: string;
  persona: string;
  server: string;
  tool: string;
  cleanup: () => Promise<void>;
}> {
  const token = randomUUID().slice(0, 8);
  const userId = randomUUID();
  const auditId = randomUUID();
  const persona = `Finance Ops ${token}`;
  const server = `Inventory ${token}`;
  const tool = `list_items_${token}`;
  psql(
    `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
      `VALUES ('${userId}', 'e2e-failed-${token}@collhive.local', 'E2E Failed Turn', 'e2e:${userId}', 'user', true);`
  );
  const conversationId = randomUUID();
  psql(`INSERT INTO conversations (id, user_id) VALUES ('${conversationId}', '${userId}');`);
  psql(
    `INSERT INTO audit_tool_calls (id, user_id, user_role, skill_group, mcp_server, mcp_tool, arguments, ` +
      `response_summary, latency_ms, status, conversation_id, error_code, error_phase, error_type, token_usage, ` +
      `cost_usd, cost_partial, timestamp) VALUES ` +
      `('${auditId}', '${userId}', 'user', '${persona}', '${server}', '${tool}', '{"account": "main"}', ` +
      `'The integration encountered an error and could not complete your request.', 2253, 'error', '${conversationId}', ` +
      `'tool_error', 'tool', 'McpCallError', '{"input_tokens": 1200, "output_tokens": 30, "requests": 2}', ` +
      `0.0012, true, now() - interval '1 minute');`
  );
  psql(
    `INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) VALUES ` +
      `(gen_random_uuid(), '${auditId}', 1, 'group_routed', 'supervisor', '{"reason": "single_persona"}'), ` +
      `(gen_random_uuid(), '${auditId}', 2, 'turn_error', 'chat', '{"code": "tool_error"}');`
  );
  return {
    token,
    persona,
    server,
    tool,
    async cleanup() {
      psql(`DELETE FROM audit_trace_events WHERE audit_event_id = '${auditId}';`);
      psql(`DELETE FROM audit_tool_calls WHERE id = '${auditId}';`);
      psql(`DELETE FROM conversations WHERE id = '${conversationId}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    },
  };
}
