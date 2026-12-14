import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Blueprint persona tools (the switch it shipped is retired;
 * every blueprint's steps run as the offering persona) — end
 * to end against the real backend:
 *
 *   1. the new-blueprint form has no persona switch; the created blueprint
 *      carries no `persona_tools` field;
 *   2. its graph (seeded through the API: trigger -> a `library_skill`
 *      step pinning skill S -> chat delivery) is attached, from the persona
 *      page's "Attach automation" panel, to a persona that does NOT offer S
 *      — refused inline with the server's sentence naming the step and the
 *      skill — then to one that does — accepted;
 *   3. the composer's step card shows the "Writes" badge, naming the
 *      write tool that persona attaches under the persona's name ("<persona>:
 *      <server>.<tool>"), and the library row carries the same "Writes" badge.
 *
 * `E2E ` prefix on every display name (globalTeardown's sweep); cleanup in
 * a `finally`.
 */
test.describe("a blueprint's steps run as the offering persona", () => {
  test("create, attach refused for a persona lacking the skill, preview names the persona's tool", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let lackingId: string | undefined;
    let skillId: string | undefined;
    let localId: string | undefined;
    let blueprintId: string | undefined;
    const blockIds: string[] = [];
    try {
      deps = await seedMinimalSkillDependencies(client);
      const offering = deps.persona;
      const lacking = await client.admin.createPersona({
        name: `E2E blueprint-persona-tools Lacking ${stamp}`,
        models: [{ model_id: deps.model.id }],
      });
      lackingId = lacking.id;
      const skill = await client.admin.createSkill({
        display_name: `E2E blueprint-persona-tools Invoice Check ${stamp}`,
        persona_id: offering.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_blueprint_read" }],
      });
      skillId = skill.id;
      // A local server whose one tool is mutating (readOnlyHint false),
      // attached to the offering persona — what the preview must name.
      const local = await client.admin.createLocalMcpServer({
        display_name: `E2E blueprint-persona-tools Local ${stamp}`,
        command: "true",
        args: [],
        env: null,
        declared_manifest: {
          tools: [
            {
              name: "e2e_blueprint_write",
              inputSchema: { type: "object" },
              annotations: { readOnlyHint: false },
            },
          ],
        },
        enabled: true,
      });
      localId = local.id;
      await client.admin.setPersonaServer(offering.id, local.mcp_server_id, { tool_names: null });

      const trigger = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "scheduled",
        display_name: `E2E blueprint-persona-tools Trigger ${stamp}`,
      });
      const action = await client.admin.createAutomationBlock({
        kind: "action",
        subtype: "ai_step",
        display_name: `E2E blueprint-persona-tools Check invoices ${stamp}`,
        config: { prompt_template: "Check the invoices." },
        max_autonomy: "read_only",
        source: "library_skill",
        source_skill_id: skill.id,
        required_skill_id: skill.id,
      });
      const delivery = await client.admin.createAutomationBlock({
        kind: "delivery",
        subtype: "chat",
        display_name: `E2E blueprint-persona-tools Delivery ${stamp}`,
      });
      blockIds.push(trigger.id, action.id, delivery.id);

      // --- 1. The new-blueprint form: no persona switch. ---
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/workflows/new");
      await expect(page.getByPlaceholder("Daily Digest")).toBeVisible();
      await expect(page.getByRole("switch")).toHaveCount(0);
      await page
        .getByPlaceholder("Daily Digest")
        .fill(`E2E blueprint-persona-tools Blueprint ${stamp}`);
      const [createResponse] = await Promise.all([
        page.waitForResponse(
          (res) =>
            res.url().includes("/api/admin/automation-blueprints") &&
            res.request().method() === "POST"
        ),
        page.getByRole("button", { name: "Create" }).click(),
      ]);
      const created = (await createResponse.json()) as {
        id: string;
        updated_at: string;
      } & Record<string, unknown>;
      blueprintId = created.id;
      expect("persona_tools" in created).toBe(false);
      await page.waitForURL(new RegExp(`/admin/automations/workflows/${blueprintId}$`));

      const [tId, aId, dId] = [crypto.randomUUID(), crypto.randomUUID(), crypto.randomUUID()];
      await client.admin.saveBlueprintGraph(blueprintId, {
        steps: [
          {
            id: tId,
            block_id: trigger.id,
            role: "trigger",
            position: 0,
            params: { interval_seconds: 3600 },
          },
          { id: aId, block_id: action.id, role: "action", position: 0, params: {} },
          { id: dId, block_id: delivery.id, role: "delivery", position: 1, params: {} },
        ],
        edges: [
          { from_step_id: tId, to_step_id: aId, outcome_key: null },
          { from_step_id: aId, to_step_id: dId, outcome_key: null },
        ],
        paths: [],
        version: created.updated_at,
      });

      // --- 2. Attach from the persona page: refused, then accepted. ---
      async function attachFrom(personaId: string, personaName: string) {
        await page.goto(`/admin/personas?persona=${personaId}`);
        await page.getByRole("button", { name: `Actions for ${personaName}` }).click();
        await page.locator(`[data-agent-id="btn-attach-automation-${personaId}"]`).click();
        await page
          .locator(`[data-agent-id="attach-automation-row-${blueprintId}"]`)
          .getByRole("button")
          .first()
          .click();
        await page.locator(`[data-agent-id="btn-confirm-attach-automations-${personaId}"]`).click();
      }

      await attachFrom(lacking.id, lacking.name);
      const refusal = page.getByTestId("attach-automations-error");
      await expect(refusal).toBeVisible();
      await expect(refusal).toContainText(`E2E blueprint-persona-tools Invoice Check ${stamp}`);
      await expect(refusal).toContainText(`E2E blueprint-persona-tools Check invoices ${stamp}`);
      await expect(refusal).toContainText(lacking.name);
      await expect(refusal).not.toContainText("API error");

      await attachFrom(offering.id, offering.name);
      await expect(page.getByTestId("attach-automations-error")).toHaveCount(0);
      // The click only sends the request: poll until the attachment shows.
      await expect
        .poll(
          async () => (await client.admin.getPersona(offering.id)).automations.map((a) => a.id),
          {
            timeout: 10000,
          }
        )
        .toContain(blueprintId);

      // --- 3. The composer's "Writes" badge names the persona's write tool. ---
      await page.goto(`/admin/automations/workflows/${blueprintId}`);
      const badge = page.getByTestId("automation-writes-badge").first();
      await expect(badge).toBeVisible({ timeout: 10000 });
      await expect(badge).toContainText("Writes");
      await expect(badge).toContainText("Each employee who enables it approves these");
      await expect(
        badge.getByTestId("automation-writes-badge-group").filter({
          hasText: new RegExp(`^${offering.name}: .+\\.e2e_blueprint_write$`),
        })
      ).toHaveCount(1);
      // --- The library row says it too. ---
      await page.goto("/admin/automations/workflows");
      await expect(page.getByTestId(`blueprint-writes-badge-${blueprintId}`)).toContainText(
        "Writes"
      );
    } finally {
      if (blueprintId) await client.admin.deleteBlueprint(blueprintId).catch(() => {});
      for (const id of blockIds) await client.admin.deleteAutomationBlock(id).catch(() => {});
      if (skillId) await client.admin.deleteSkill(skillId).catch(() => {});
      if (lackingId) await client.admin.deletePersona(lackingId).catch(() => {});
      if (deps) {
        await client.admin.deletePersona(deps.persona.id).catch(() => {});
      }
      if (localId) await client.admin.deleteLocalMcpServer(localId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
