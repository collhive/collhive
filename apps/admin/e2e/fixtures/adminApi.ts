import { randomUUID } from "node:crypto";
import { type CollHiveClient, createClient } from "@collhive/api-client";
import { psql, sqlQuote } from "./db";

/**
 * Node-side API helper for seeding/cleaning up admin entities directly
 * against the backend REST API (`packages/api-client`, plain `fetch` under
 * the hood — see `docs/claude-roles/CLAUDE-CODER.md` "e2e (admin portal)"). Each test seeds
 * and tears down its own data; nothing here is a shared fixture across
 * tests (harness requirement).
 *
 * `token: "dev"` is the literal dev-bypass bearer token
 * (`DEV_AUTH_TOKEN` default) — same identity the UI logs in as via
 * `loginAsDevAdmin`. Using the API client (not raw `fetch`) keeps this
 * helper honest against the same typed contract the admin portal itself
 * calls through.
 */
export function adminApiClient(): CollHiveClient {
  const baseUrl = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";
  return createClient({
    baseUrl,
    getToken: () => "dev",
  });
}

/** A minimal MCP server + model + persona chain, good enough to hang a skill off (a skill
 * reaches users through a persona offering it). */
export async function seedMinimalSkillDependencies(client: CollHiveClient) {
  const provider = await client.admin.createProvider({
    name: `e2e-provider-${Date.now()}`,
    kind: "openai_compatible",
    base_url: "https://example.invalid/v1",
    api_key: "e2e-fake-key-not-real",
  });
  const model = await client.admin.createModel(provider.id, {
    model_identifier: "e2e-fake-model",
    display_name: "E2E Fake Model",
  });
  const server = await client.admin.createMcpServer({
    display_name: `E2E MCP Server ${Date.now()}`,
    base_url: "https://example.invalid/mcp",
  });
  const persona = await client.admin.createPersona({
    name: `E2E Persona ${Date.now()}`,
    models: [{ model_id: model.id }],
  });

  return {
    provider,
    model,
    server,
    persona,
    async cleanup() {
      // Reverse FK order: the persona runs on the model (a delete blocker);
      // skills the caller hung off it must already be gone.
      await client.admin.deletePersona(persona.id).catch(() => {});
      await client.admin.deleteMcpServer(server.id).catch(() => {});
      await client.admin.deleteModel(provider.id, model.id).catch(() => {});
      await client.admin.deleteProvider(provider.id).catch(() => {});
    },
  };
}

/**
 * Populated-state fixtures for the contrast walk (at least one populated state per table page). Builds
 * on `seedMinimalSkillDependencies`'s provider/model/server/persona — a
 * second persona (needs the model), a skill (offered by the first persona,
 * declaring the server's tool), a user, a trigger block, a blueprint,
 * a local MCP server, and an API wrapper (the latter
 * two so the walk can visit `/admin/tools/mcp-servers/local/[id]/edit` and the
 * wrapper row's Edit/Test-operation InlinePanels). Every `create*` body
 * below is copied from an EXISTING, already-passing e2e spec's own
 * known-good shape (personas.spec.ts, blueprints-api.spec.ts)
 * rather than guessed against the schema — see each call's own comment
 * for which spec it was copied from.
 *
 * Before this, the walk
 * never saw a populated `audit_tool_calls` row at all — the Overview's
 * "Recent activity" list and the Audit page's "Employee Tool Calls" tab
 * both rendered their empty state on every route visit, so `StatusBadge`'s
 * `error`/`rbac_denied` variants (the pair whose --color-error-on-elevated
 * fix this same slice makes — see `StatusBadge.tsx`'s header comment) were
 * never actually sampled by a live render, only reasoned about from the
 * static token-pairs test. `psql` (not the REST API — `audit_tool_calls`/
 * `audit_admin_actions` are append-only with no admin-facing create
 * endpoint, by design) inserts two `audit_tool_calls` rows (one `error`,
 * one `rbac_denied` — the two labels named in that comment) and one
 * `audit_admin_actions` row (`failed`, same broken token pair —
 * `AdminActionsTab` was equally empty in the walk) directly, mirroring
 * "Field population by status" in ARCHITECTURE.md for each status.
 */
export async function seedContrastWalkFixtures(
  client: CollHiveClient,
  deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>>
) {
  // Shape from personas.spec.ts.
  const persona = await client.admin.createPersona({
    name: `E2E Contrast Persona ${Date.now()}`,
    models: [{ model_id: deps.model.id }],
  });
  // Shape from personas.spec.ts.
  const skill = await client.admin.createSkill({
    display_name: `E2E Contrast Skill ${Date.now()}`,
    persona_id: deps.persona.id,
    tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_contrast_tool" }],
  });
  const user = await client.admin.createUser({
    email: `e2e-contrast-${Date.now()}@example.invalid`,
    display_name: "E2E Contrast User",
    role: "user",
  });
  // Shape from blueprints-api.spec.ts — a trigger/scheduled block
  // needs no extra config.
  const block = await client.admin.createAutomationBlock({
    kind: "trigger",
    subtype: "scheduled",
    display_name: `E2E Contrast Trigger ${Date.now()}`,
  });
  // An action/ai_step block with
  // source="free_prompt" (shape from admin-composer-ui.spec.ts) — the
  // ONLY block subtype that renders AiStepSourceFields.tsx's "context
  // envelope" chip, which is what the contrast-walk fix in this same
  // commit is actually about. The pre-existing trigger/scheduled fixture
  // above never rendered it, so the walk could pass while that chip's
  // real light-theme failure went unseen (measured: red before this
  // fixture existed, green after — see the walk's own routes() below).
  const aiStepBlock = await client.admin.createAutomationBlock({
    kind: "action",
    subtype: "ai_step",
    display_name: `E2E Contrast AI Step ${Date.now()}`,
    config: { prompt_template: "Say hello." },
    source: "free_prompt",
  });
  const blueprint = await client.admin.createBlueprint({
    display_name: `E2E Contrast Blueprint ${Date.now()}`,
  });
  // A local MCP server, so the contrast walk can visit
  // its own dedicated edit route (`/admin/tools/mcp-servers/local/[id]/edit`).
  const localServer = await client.admin.createLocalMcpServer({
    display_name: `E2E Contrast Local ${Date.now()}`,
    command: "true",
    args: [],
    env: null,
    declared_manifest: {},
    enabled: true,
  });
  // An API wrapper (HTTP, one operation), so the walk
  // can visit its own "Edit wrapper"/"Test operation" InlinePanels.
  const wrapper = await client.admin.createWrapper({
    display_name: `E2E Contrast Wrapper ${Date.now()}`,
    transport: "http",
    base_config: { base_url: "https://example.invalid" },
    token_injection: { type: "header", name: "Authorization", value_template: "Bearer {token}" },
    operations: [
      {
        name: "ping",
        description: "No-op",
        method: "GET",
        path: "/ping",
        parameters: [],
        response_shape: null,
        enabled: true,
      },
    ],
  });

  // An `error` and an `rbac_denied` audit_tool_calls row
  // (no admin-facing create endpoint; audit is append-only by design, so
  // this is direct SQL, same posture as `seedEmployeeSession` above) so
  // the Overview's "Recent activity" list and the Audit page's "Employee
  // Tool Calls" tab both render a populated StatusBadge for the walk.
  // Shapes follow ARCHITECTURE.md's "Field population by status" matrix:
  // `error` (MCP-side, after dispatch) populates every column;
  // `rbac_denied` (skill-level) populates skill_group/skill_name only
  // (the `skill_group` audit column carries the persona name).
  const auditErrorId = randomUUID();
  const auditRbacDeniedId = randomUUID();
  // `*.display_name` are free text (unlike the
  // ids/enum strings elsewhere in this INSERT, which can never contain a
  // quote) — `sqlQuote()` so this survives a future fixture name that
  // happens to contain an apostrophe.
  const roleName = sqlQuote(user.user.role);
  const groupName = sqlQuote(deps.persona.name);
  const skillName = sqlQuote(skill.display_name);
  const serverName = sqlQuote(deps.server.display_name);
  psql(
    `INSERT INTO audit_tool_calls ` +
      `(id, user_id, user_role, skill_group, skill_name, subagent_model_id, mcp_server, mcp_tool, arguments, response_summary, latency_ms, status) ` +
      `VALUES ('${auditErrorId}', '${user.id}', '${roleName}', '${groupName}', '${skillName}', '${deps.model.id}', '${serverName}', 'e2e_contrast_tool', '{}'::jsonb, 'E2E contrast fixture: simulated tool error', 120, 'error');`
  );
  psql(
    `INSERT INTO audit_tool_calls ` +
      `(id, user_id, user_role, skill_group, skill_name, status) ` +
      `VALUES ('${auditRbacDeniedId}', '${user.id}', '${roleName}', '${groupName}', '${skillName}', 'rbac_denied');`
  );
  // A `failed` audit_admin_actions row (same broken
  // StatusBadge token pair; AdminActionsTab was equally empty in the walk).
  const adminActionId = randomUUID();
  psql(
    `INSERT INTO audit_admin_actions ` +
      `(id, admin_user_id, action_type, status) ` +
      `VALUES ('${adminActionId}', '${user.id}', 'role_updated', 'failed');`
  );

  return {
    persona,
    skill,
    user,
    block,
    aiStepBlock,
    blueprint,
    localServer,
    wrapper,
    async cleanup() {
      await client.admin.deleteWrapper(wrapper.id).catch(() => {});
      await client.admin.deleteLocalMcpServer(localServer.id).catch(() => {});
      await client.admin.deleteBlueprint(blueprint.id).catch(() => {});
      await client.admin.deleteAutomationBlock(aiStepBlock.id).catch(() => {});
      await client.admin.deleteAutomationBlock(block.id).catch(() => {});
      // The three audit rows above FK-reference `user` (RESTRICT, no
      // ondelete — append-only audit must never silently cascade-delete)
      // — remove them before the user itself. Failures here are logged,
      // not silently swallowed: unlike the REST
      // deletes below (where `.catch(() => {})` legitimately means
      // "already gone, fine"), a failure on THESE two raw-SQL deletes
      // means the audit rows survive and the user delete just
      // below will then fail their own FK-RESTRICT check too — worth
      // knowing about in the test's own output rather than a perfectly
      // silent stranded row.
      try {
        psql(`DELETE FROM audit_admin_actions WHERE id = '${adminActionId}';`);
      } catch (err) {
        console.warn(
          `seedContrastWalkFixtures cleanup: failed to delete audit_admin_actions row ${adminActionId}:`,
          err
        );
      }
      try {
        psql(
          `DELETE FROM audit_tool_calls WHERE id IN ('${auditErrorId}', '${auditRbacDeniedId}');`
        );
      } catch (err) {
        console.warn(
          `seedContrastWalkFixtures cleanup: failed to delete audit_tool_calls rows ${auditErrorId}/${auditRbacDeniedId}:`,
          err
        );
      }
      await client.admin.deleteUser(user.id).catch(() => {});
      await client.admin.deleteSkill(skill.id).catch(() => {});
      await client.admin.deletePersona(persona.id).catch(() => {});
    },
  };
}
