import { databaseExists, databaseIsMigrated, E2E_DB, psql } from "./fixtures/db";
import { MOCK_MODEL_DISPLAY_NAME, MOCK_PROVIDER_NAME } from "./fixtures/mockLlm";

/**
 * Best-effort sweep for e2e-created entities that outlive their own test's
 * `finally` — a throw before a variable was even assigned (so there was
 * nothing for that test's own cleanup to reach), an interrupted run, or a
 * killed worker. Runs once at the end of the whole suite.
 *
 * Every fixture/spec in this harness names what it creates with one of two
 * prefixes (see `fixtures/adminApi.ts` / `fixtures/db.ts` for the existing
 * convention this formalizes): `e2e-` for slug-like `name` columns
 * providers), `E2E ` for human-readable `display_name` columns (skills,
 * servers, models, blocks). This deletes anything matching either
 * prefix, in FK-safe child-before-parent order, and treats each statement as
 * independent — one table having nothing to delete (or a table not existing
 * in an older DB) must not stop the sweep from reaching the rest.
 *
 * Deliberately NOT a replacement for each spec's own `try`/`finally` —
 * this only runs once per whole run, so residue from test N is still
 * visible to (and could affect) test N+1 within the same run. It exists to
 * stop residue from accumulating ACROSS runs, not within one.
 */
function sweep(label: string, sql: string): void {
  try {
    psql(sql);
  } catch (err) {
    // Best-effort: log and keep going. A run where one leftover row survives
    // a teardown sweep is far better than a run whose LAST reported state is
    // a teardown crash masking the real test results above it.
    console.warn(`e2e globalTeardown: sweep step "${label}" failed (continuing): ${err}`);
  }
}

/**
 * The two `fixtures/mockLlm.ts` rows are deliberately STABLE —
 * created once by name, reused across every run, never deleted (see that
 * file's module docstring for why: no `ondelete` on the `system_config`
 * FKs, plus append-only `audit_tool_calls` rows once a real turn runs
 * against the mock, both of which made per-run create+delete wedge the DB
 * on an interrupted run). They match this harness's own `e2e-`/`E2E `
 * naming convention (so they still read as e2e infrastructure), so the
 * general sweep below explicitly excludes them by exact name — a distinct
 * reserved prefix would also have worked, but an explicit exclusion keeps
 * them discoverable under the one naming convention instead of a second,
 * parallel one just for these two rows.
 *
 * The names and the `system_config` field list are imported from
 * `fixtures/mockLlm.ts` (`MOCK_PROVIDER_NAME`/`MOCK_MODEL_DISPLAY_NAME`/
 * `MOCK_TARGET_FIELDS`) rather than redeclared here — the two files had drifted into two independent copies of the
 * same two strings (and this file's own hardcoded two-field `UPDATE` was a
 * silent THIRD copy of `MOCK_TARGET_FIELDS`), so a rename in one could
 * silently disarm this sweep/backstop without either test suite noticing.
 */
export default async function globalTeardown(): Promise<void> {
  // This guard's original comment claimed Playwright
  // reaches globalTeardown after `globalSetup.ts`'s `checkDatabaseExists`
  // (now `checkDatabaseReady`) rejects a missing/unmigrated database --
  // that's no longer true: those checks call `fail()` (`process.exit(1)`),
  // which kills the process outright and skips `globalTeardown` entirely.
  // This guard is a backstop for the checks in `globalSetup.ts` that still
  // `throw` (a real exception, which Playwright DOES still catch and then
  // run `globalTeardown` afterwards) -- `checkSigningKeyMatches`'s psql
  // call and the inline `dev_auth_enabled` check. If either of those fires
  // while the database is missing or unmigrated (e.g. `E2E_DATABASE`
  // pointed at a bare `createdb`'d database while the backend itself is up
  // against a different, healthy one), every
  // `sweep()` call below would otherwise fail its own `psql` connection or
  // query with "database ... does not exist" / "relation ... does not
  // exist", turning one clear message into a wall of a dozen more of them.
  // Also covers "exists but never migrated", not just "doesn't exist" —
  // both produce the identical wall of `relation` errors.
  if (!databaseExists(E2E_DB) || !databaseIsMigrated(E2E_DB)) {
    console.warn(
      `e2e globalTeardown: database "${E2E_DB}" does not exist or is not migrated -- skipping sweep.`
    );
    return;
  }

  // 0) Backstop for a run killed before its own `mockLlm.ts` `restore()`
  //    ran: any field in `MOCK_TARGET_FIELDS` can be left pointing at the
  //    stable mock model (which step 4 below will NOT delete — see above),
  //    and because that row is never deleted, a subsequent spec's own
  //    `restore()` would read that leaked value as the "prior" config and
  //    restore back to it, not to the real pre-mock value. NULL it here,
  //    before any other sweep, so a stale reference doesn't survive a
  //    killed run — a NULL/unconfigured field is a safe fallback even
  //    though the true prior value is unrecoverable once lost this way.
  sweep(
    "system model lists left naming the stable mock LLM model",
    `DELETE FROM system_model_entries WHERE model_id IN ` +
      `(SELECT id FROM llm_models WHERE display_name = '${MOCK_MODEL_DISPLAY_NAME}');`
  );

  // 1) sessions + users bound to an e2e-seeded employee identity
  //    (fixtures/db.ts::seedEmployeeSession — email is `e2e-employee-...`).
  sweep(
    "web_sessions for e2e users",
    "DELETE FROM web_sessions WHERE user_id IN (SELECT id FROM users WHERE email LIKE 'e2e-%');"
  );
  // A leftover profile would narrow whoever it is assigned to
  // (the dev admin included) — delete it; its users are un-assigned by the
  // FK's ON DELETE SET NULL.
  sweep("e2e security_profiles", "DELETE FROM security_profiles WHERE name LIKE 'E2E %';");
  // A leftover group would grant its members access (members and
  // persona links CASCADE from the group).
  sweep("e2e groups", "DELETE FROM groups WHERE name LIKE 'E2E %';");
  sweep("e2e users", "DELETE FROM users WHERE email LIKE 'e2e-%';");

  // 2) skills (skill_tools CASCADEs from skill_id) before servers.
  // (The roles tables and their role_skill_assignments sweep went with
  // the roles removal; skill groups — personas are swept below.)
  sweep("e2e skills", "DELETE FROM skills WHERE display_name LIKE 'E2E %';");
  sweep("e2e mcp_servers", "DELETE FROM mcp_servers WHERE display_name LIKE 'E2E %';");
  // 3) personas (they no longer cascade from a skill group):
  //    persona_skills / persona_automations / user_personas /
  //    conversation_personas CASCADE from the persona.
  sweep("e2e personas", "DELETE FROM personas WHERE name LIKE 'E2E %';");
  // 3b) model chains: a backup-list entry naming a chain is
  //     ON DELETE RESTRICT, so first drop any (non-e2e owner's) entry still
  //     naming an e2e chain — e.g. a Models setting a killed run never
  //     restored; e2e personas/skills took theirs with them above. Members
  //     CASCADE from the chain.
  sweep(
    "model-list entries naming an e2e chain",
    ["persona_model_entries", "skill_model_entries", "system_model_entries"]
      .map(
        (table) =>
          `DELETE FROM ${table} WHERE chain_id IN (SELECT id FROM model_chains WHERE name LIKE 'E2E %');`
      )
      .join(" ")
  );
  sweep("e2e model_chains", "DELETE FROM model_chains WHERE name LIKE 'E2E %';");

  // 4) llm_models, then llm_provider_credentials, before llm_providers
  //    (both FKs have no ON DELETE and default to RESTRICT — a
  //    provider-with-credentials created via `client.admin.createProvider`,
  //    which always writes a credentials row, fails to delete otherwise;
  //    caught for real running this sweep against actual `adminApi.ts`
  //    residue). Excludes the stable mock-LLM provider/model by exact name
  //    — see the module-level comment above; those two rows are reused
  //    forever, never one-off residue for this sweep to catch.
  // A Models-page setting a killed run never restored (e.g. a guard
  // spec) would block its e2e model's delete — a model a list holds cannot
  // be deleted (the entry FK is RESTRICT). Drop any entry that
  // still names a one-off e2e model.
  sweep(
    "model-list entries left naming an e2e model",
    ["persona_model_entries", "skill_model_entries", "system_model_entries"]
      .map(
        (table) =>
          `DELETE FROM ${table} WHERE model_id IN ` +
          `(SELECT id FROM llm_models WHERE display_name LIKE 'E2E %' AND display_name <> '${MOCK_MODEL_DISPLAY_NAME}');`
      )
      .join(" ")
  );
  sweep(
    "e2e llm_models",
    `DELETE FROM llm_models WHERE display_name LIKE 'E2E %' AND display_name <> '${MOCK_MODEL_DISPLAY_NAME}';`
  );
  sweep(
    "e2e llm_provider_credentials",
    "DELETE FROM llm_provider_credentials WHERE provider_id IN " +
      `(SELECT id FROM llm_providers WHERE name LIKE 'e2e-%' AND name <> '${MOCK_PROVIDER_NAME}');`
  );
  sweep(
    "e2e llm_providers",
    `DELETE FROM llm_providers WHERE name LIKE 'e2e-%' AND name <> '${MOCK_PROVIDER_NAME}';`
  );

  // 5) admin automation blueprints (blueprints-api.spec.ts / assistant-create-blueprint.spec.ts
  //    are the first specs in this harness to create `automations`/
  //    `automation_steps` rows at all, so this backstop is needed).
  //    `automation_instances.blueprint_id` is ON DELETE RESTRICT
  //    (a blueprint with live instances can't be deleted out from under
  //    them — see ARCHITECTURE.md's blueprint/instance split), so
  //    instances must be swept BEFORE the blueprint row itself; everything
  //    else (automation_instance_steps, automation_runs,
  //    automation_run_deliveries, both webhook sidecar tables via either
  //    instance_id or automation_id, automation_steps/edges/paths,
  //    persona_automations) CASCADEs from one of those two deletes, so
  //    there is nothing else to sweep explicitly.
  sweep(
    "e2e automation_instances",
    "DELETE FROM automation_instances WHERE blueprint_id IN " +
      "(SELECT id FROM automations WHERE display_name LIKE 'E2E %');"
  );
  sweep("e2e automations", "DELETE FROM automations WHERE display_name LIKE 'E2E %';");

  // 6) automation_blocks — swept AFTER automations/automation_steps above
  //    (automation_steps.block_id is ON DELETE RESTRICT; a block still
  //    referenced by an orphaned step would otherwise fail this delete).
  sweep("e2e automation_blocks", "DELETE FROM automation_blocks WHERE display_name LIKE 'E2E %';");
}
