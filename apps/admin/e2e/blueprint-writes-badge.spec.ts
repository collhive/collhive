import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Write automations for admin templates: the "Writes" badge.
 *
 * A blueprint whose AI step runs as a persona that attaches a write tool shows, in the admin
 * composer, a "Writes" badge listing the tool under the persona's name (informational: each
 * employee who enables the template approves it for their own instance), and the library row
 * carries a "Writes" badge too. A blueprint of a persona with no write tool shows neither.
 *
 * `E2E ` prefix on every display name (globalTeardown's sweep); cleanup in a `finally`.
 */
test.describe("a template's Writes badge", () => {
  test("the composer step and the library row say which tools could make changes", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let localId: string | undefined;
    const blueprintIds: string[] = [];
    const blockIds: string[] = [];
    try {
      deps = await seedMinimalSkillDependencies(client);
      const persona = deps.persona;
      const local = await client.admin.createLocalMcpServer({
        display_name: `E2E blueprint-writes-badge Local ${stamp}`,
        command: "true",
        args: [],
        env: null,
        declared_manifest: {
          tools: [
            {
              name: "e2e_badge_write",
              inputSchema: { type: "object" },
              annotations: { readOnlyHint: false },
            },
          ],
        },
        enabled: true,
      });
      localId = local.id;

      const trigger = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "scheduled",
        display_name: `E2E blueprint-writes-badge Trigger ${stamp}`,
      });
      const action = await client.admin.createAutomationBlock({
        kind: "action",
        subtype: "ai_step",
        display_name: `E2E blueprint-writes-badge Do the thing ${stamp}`,
        config: { prompt_template: "Do the thing." },
        max_autonomy: "read_only",
        source: "free_prompt",
      });
      const delivery = await client.admin.createAutomationBlock({
        kind: "delivery",
        subtype: "chat",
        display_name: `E2E blueprint-writes-badge Delivery ${stamp}`,
      });
      blockIds.push(trigger.id, action.id, delivery.id);

      async function makeBlueprint(name: string): Promise<string> {
        const created = await client.admin.createBlueprint({ display_name: name });
        blueprintIds.push(created.id);
        const [t, a, d] = [crypto.randomUUID(), crypto.randomUUID(), crypto.randomUUID()];
        await client.admin.saveBlueprintGraph(created.id, {
          steps: [
            {
              id: t,
              block_id: trigger.id,
              role: "trigger",
              position: 0,
              params: { interval_seconds: 3600 },
            },
            { id: a, block_id: action.id, role: "action", position: 0, params: {} },
            { id: d, block_id: delivery.id, role: "delivery", position: 1, params: {} },
          ],
          edges: [
            { from_step_id: t, to_step_id: a, outcome_key: null },
            { from_step_id: a, to_step_id: d, outcome_key: null },
          ],
          paths: [],
          version: created.updated_at,
        });
        await client.admin.attachAutomationToPersona(persona.id, created.id);
        return created.id;
      }

      // No write tool attached yet: no badge anywhere.
      const quiet = await makeBlueprint(`E2E blueprint-writes-badge Quiet ${stamp}`);
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/workflows");
      await expect(page.getByText(`E2E blueprint-writes-badge Quiet ${stamp}`)).toBeVisible();
      await expect(page.getByTestId(`blueprint-writes-badge-${quiet}`)).toHaveCount(0);

      // The persona now attaches a write tool: the badge shows, grouped under the persona.
      await client.admin.setPersonaServer(persona.id, local.mcp_server_id, { tool_names: null });
      await page.goto("/admin/automations/workflows");
      await expect(page.getByTestId(`blueprint-writes-badge-${quiet}`)).toContainText("Writes");
      await page.goto(`/admin/automations/workflows/${quiet}`);
      const badge = page.getByTestId("automation-writes-badge").first();
      await expect(badge).toBeVisible({ timeout: 10000 });
      await expect(badge).toContainText("Each employee who enables it approves these");
      await expect(
        badge.getByTestId("automation-writes-badge-group").filter({
          hasText: new RegExp(`^${persona.name}: .+\\.e2e_badge_write$`),
        })
      ).toHaveCount(1);
      // Not the red "blocked" marker of the read-only days.
      await expect(page.getByTestId("automation-blocked-marker")).toHaveCount(0);
    } finally {
      for (const id of blueprintIds) await client.admin.deleteBlueprint(id).catch(() => {});
      for (const id of blockIds) await client.admin.deleteAutomationBlock(id).catch(() => {});
      if (deps) await client.admin.deletePersona(deps.persona.id).catch(() => {});
      if (localId) await client.admin.deleteLocalMcpServer(localId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
