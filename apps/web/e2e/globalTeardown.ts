import { databaseExists, databaseIsMigrated, E2E_DB, psql } from "../../admin/e2e/fixtures/db";
import { MOCK_MODEL_DISPLAY_NAME } from "../../admin/e2e/fixtures/mockLlm";

/**
 * Best-effort sweep for e2e-created entities that outlive their own test's
 * `finally` — mirrors `apps/admin/e2e/globalTeardown.ts` exactly in shape, scoped to this harness's own database
 * (`collhive_e2e_chat`, via `E2E_DATABASE` — see `playwright.config.ts`) and
 * its own naming convention.
 *
 * `psql` is IMPORTED from the admin harness's `fixtures/db.ts` rather than
 * copied — it is a thin, already-database-agnostic wrapper (`psql(sql)` runs
 * against whatever `E2E_DATABASE` names, defaulting to `collhive_e2e` only
 * when unset) with nothing admin-specific in it. `playwright.config.ts` sets
 * `process.env.E2E_DATABASE = process.env.E2E_DATABASE ?? "collhive_e2e_chat"`
 * at config-module load time, before this file (or anything it imports) is
 * ever evaluated, so `db.ts`'s own `export const E2E_DB =
 * process.env.E2E_DATABASE ?? "collhive_e2e"` picks up `collhive_e2e_chat` the
 * first time it's read — PROVIDED `E2E_DATABASE` isn't already set in the
 * environment this run inherits (NOTE): the config's `??`
 * only supplies the `collhive_e2e_chat` default when the var is unset, it
 * never overrides an explicit value. This harness never touches
 * `collhive_e2e` as long as `E2E_DATABASE` is left unset (the documented,
 * expected way to run it) — an explicit `E2E_DATABASE=collhive_e2e` in the
 * calling shell would defeat this and is the caller's mistake to avoid, not
 * something this file can guard against.
 *
 * Naming convention: every entity this harness's fixtures create is named
 * with the prefix `E2E Chat ` on its `display_name` (skills, skill groups,
 * local MCP servers) — deliberately distinct from the admin harness's own
 * `E2E `/`e2e-` prefixes. This margin only holds ONE WAY, and is documented
 * here as such (it does not guarantee "can never collide"): the admin harness's own sweep matches on
 * `display_name LIKE 'E2E %'`, and `'E2E Chat foo'` matches that pattern —
 * so if the two harnesses were ever pointed at the same database by
 * mistake, the ADMIN sweep would delete this harness's rows too, while this
 * harness's own narrower `'E2E Chat %'` pattern would NOT match the admin
 * harness's non-"Chat" rows. This used to be true "by design" because the
 * two harnesses ran against separate databases (`collhive_e2e` /
 * `collhive_e2e_chat`) unconditionally — that is NO LONGER the real guarantee
 *`make e2e`/`scripts/e2e-up.sh` deliberately run BOTH
 * suites against ONE shared database by default (see that script's own
 * header, and docs/claude-roles/CLAUDE-CODER.md's "e2e (web)" section, for why), so the
 * one-way collision this paragraph describes is live in the DEFAULT
 * `make e2e` path, not just a misconfiguration. It stays harmless in
 * practice only because each suite's teardown runs to completion before
 * the OTHER suite's rows exist (see docs/claude-roles/CLAUDE-CODER.md). The
 * prefix distinction is a readability convention (so a row reads as "chat
 * harness" infrastructure at a glance), not a safety net this file can
 * rely on for isolation any more. The
 * auto-derived skill slug (`skills.name`) inherits an `e2e-chat-...` form from
 * `slugify(display_name)` for free; an MCP server has no slug, so
 * its `display_name` carries the prefix itself.
 *
 * The mock LLM provider/model rows (`e2e-mock-llm` / "E2E Mock LLM" — see
 * `apps/admin/e2e/fixtures/mockLlm.ts`) are STABLE and deliberately excluded
 * from every sweep step below — they are shared infrastructure this harness
 * reuses by import, never created or deleted by this file. The
 * model list(s) this harness points at the mock
 * (`supervisor`, via `pointModelAtMockLlm`) ARE swept, though: see
 * step 0 below.
 */
function sweep(label: string, sql: string): void {
  try {
    psql(sql);
  } catch (err) {
    // Best-effort: log and keep going — one leftover row surviving a
    // teardown sweep is far better than a run whose LAST reported state is
    // a teardown crash masking the real test results above it.
    console.warn(`e2e (web) globalTeardown: sweep step "${label}" failed (continuing): ${err}`);
  }
}

export default async function globalTeardown(): Promise<void> {
  // Mirrors `apps/admin/e2e/globalTeardown.ts`'s own
  // guard exactly -- this is a backstop for the checks in
  // `globalSetup.ts` that still `throw` (a real exception Playwright DOES
  // still catch, then runs `globalTeardown` afterwards) -- the inline
  // `dev_auth_enabled` check and `checkRewriteMatchesBackend` -- NOT for
  // `checkDatabaseReady`, which calls `fail()` (`process.exit(1)`) and so
  // never reaches this file at all. If one of the throwing checks fires
  // while the database is missing or unmigrated, every `sweep()` call
  // below would otherwise fail its own `psql` connection or query with
  // "database ... does not exist" / "relation ... does not exist". Skip the whole sweep in that case.
  if (!databaseExists(E2E_DB) || !databaseIsMigrated(E2E_DB)) {
    console.warn(
      `e2e (web) globalTeardown: database "${E2E_DB}" does not exist or is not migrated -- skipping sweep.`
    );
    return;
  }

  // 0) Backstop for a run killed before its own `pointModelAtMockLlm(...)
  //    .restore()` ran. The prior docstring here
  //    reasoned that this backstop was unnecessary because `restore()`
  //    always runs in a `finally` — but a `finally` only runs within the
  //    process that's executing it, and a killed process (a `SIGKILL`'d
  //    worker, an interrupted CI run) never reaches it at all. Left
  //    un-backstopped, a killed run leaves the `supervisor` list
  //    naming the stable mock model (never deleted — see the module
  //    docstring), and the NEXT clean run's own `restore()` reads that
  //    leaked value as the "prior" config and restores back to it instead
  //    of the real pre-mock value — permanently wedged. Mirrors
  //    `apps/admin/e2e/globalTeardown.ts`'s own step 0 exactly, importing the
  //    same `MOCK_TARGET_FIELDS`/`MOCK_MODEL_DISPLAY_NAME` from
  //    `fixtures/mockLlm.ts` rather than declaring a second field list that
  //    could drift from that one (a lesson applied
  //    here from the start).
  sweep(
    "system model lists left naming the stable mock LLM model",
    `DELETE FROM system_model_entries WHERE model_id IN ` +
      `(SELECT id FROM llm_models WHERE display_name = '${MOCK_MODEL_DISPLAY_NAME}');`
  );

  // 0a) a run killed before its own `finally` leaves the
  //     workspace chat policy on with an e2e blacklist — every later chat
  //     spec would then make an unscripted guard call. Only a policy this
  //     harness set (its blacklist is `E2E Chat `-prefixed) is reset.
  sweep(
    "e2e-chat workspace chat policy",
    "UPDATE system_config SET chat_policy_enabled = false, chat_policy_blacklist = NULL, " +
      "chat_policy_refusal_message = NULL WHERE chat_policy_blacklist LIKE 'E2E Chat %';"
  );

  // 0b) security profiles: a leftover one would stay assigned
  //     to the dev admin and narrow every later chat spec. Deleting it
  //     un-assigns its users (ON DELETE SET NULL).
  sweep(
    "e2e-chat security_profiles",
    "DELETE FROM security_profiles WHERE name LIKE 'E2E Chat %';"
  );

  // 2) skills (skill_tools CASCADEs from skill_id; persona_skills CASCADEs
  //    from skill_id too) before personas and servers. A personal skill
  //    taught by a spec is named `E2E Chat ...` too, so this also removes
  //    personal skills (cascaded by their home persona anyway).
  sweep("e2e-chat skills", "DELETE FROM skills WHERE display_name LIKE 'E2E Chat %';");

  // 3) personas (no skill groups to cascade from any more):
  //    the ones the fixtures created. Each CASCADEs its persona_skills rows,
  //    user_personas connections and the personal skills living on it.
  sweep("e2e-chat personas", "DELETE FROM personas WHERE name LIKE 'E2E Chat %';");

  // 4) mcp_servers (local kind) — local_mcp_servers sidecar CASCADEs from
  //    mcp_servers.id; skill_tools referencing these were already removed
  //    with their owning skills in step 2.
  sweep("e2e-chat mcp_servers", "DELETE FROM mcp_servers WHERE display_name LIKE 'E2E Chat %';");

  // 5) conversations + messages the dev-admin identity accumulated while
  //    driving a real chat turn (conversations carry no display_name to
  //    prefix-match on — every conversation belongs to the fixed dev-admin
  //    user this harness always logs in as, so this is scoped by
  //    `users.email` instead, mirroring how the admin harness's own sweep
  //    scopes step 1 by `users.email LIKE 'e2e-%'`). `messages` CASCADEs
  //    from `conversation_id`.
  sweep(
    "e2e-chat dev-admin conversations",
    "DELETE FROM conversations WHERE user_id IN " +
      "(SELECT id FROM users WHERE sso_subject = 'dev:bypass');"
  );
}
