import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The persona health marker, end to end
 * against the real backend. Every blueprint's steps run as the persona
 * through which the employee reaches it; a persona that stops offering a
 * step's skill (the skill detached from it after the blueprint was attached
 * — the attach itself is refused) leaves the blueprint needing attention:
 *
 *   1. the blueprint list and the composer show "Needs attention" naming the
 *      persona, the skill and the step — with no "Turn on" button and no
 *      persona switch anywhere;
 *   2. once the persona offers the skill again, the band disappears.
 *
 * `E2E ` prefix on every display name (globalTeardown's sweep); cleanup in
 * a `finally`.
 */
test.describe("a blueprint whose persona misses a step's skill needs attention", () => {
  test("needs attention without a Turn on button, then clear once the persona offers the skill", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let financeId: string | undefined;
    let skillId: string | undefined;
    let blueprintId: string | undefined;
    const blockIds: string[] = [];
    try {
      deps = await seedMinimalSkillDependencies(client);
      const finance = await client.admin.createPersona({
        name: `E2E blueprint-persona-skill-readiness Finance ${stamp}`,
        models: [{ model_id: deps.model.id }],
      });
      financeId = finance.id;
      const skillName = `E2E blueprint-persona-skill-readiness Invoice Check ${stamp}`;
      const skill = await client.admin.createSkill({
        display_name: skillName,
        persona_id: finance.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_readiness_read" }],
      });
      skillId = skill.id;

      const trigger = await client.admin.createAutomationBlock({
        kind: "trigger",
        subtype: "scheduled",
        display_name: `E2E blueprint-persona-skill-readiness Trigger ${stamp}`,
      });
      const actionName = `E2E blueprint-persona-skill-readiness Check invoices ${stamp}`;
      const action = await client.admin.createAutomationBlock({
        kind: "action",
        subtype: "ai_step",
        display_name: actionName,
        config: { prompt_template: "Check the invoices." },
        max_autonomy: "read_only",
        source: "library_skill",
        source_skill_id: skill.id,
        required_skill_id: skill.id,
      });
      const delivery = await client.admin.createAutomationBlock({
        kind: "delivery",
        subtype: "chat",
        display_name: `E2E blueprint-persona-skill-readiness Delivery ${stamp}`,
      });
      blockIds.push(trigger.id, action.id, delivery.id);

      const blueprintName = `E2E blueprint-persona-skill-readiness Blueprint ${stamp}`;
      const created = await client.admin.createBlueprint({ display_name: blueprintName });
      blueprintId = created.id;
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
      // Attached while Finance offers the skill (accepted), then the skill
      // leaves Finance — the mismatch the run refuses and the band reports.
      await client.admin.attachAutomationToPersona(finance.id, blueprintId);
      await client.admin.detachSkillFromPersona(finance.id, skill.id);

      // --- 1. Needs attention: on the list and in the composer. ---
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/workflows");
      const row = page.locator("tr", { hasText: blueprintName });
      const band = row.getByTestId("persona-skill-readiness");
      await expect(band).toHaveAttribute("data-ready", "false");
      await expect(band).toContainText("Needs attention");
      await expect(band).toContainText(`${finance.name} does not offer ${skillName}`);
      await expect(band).toContainText(actionName);
      await expect(page.getByRole("button", { name: "Turn on" })).toHaveCount(0);

      await page.goto(`/admin/automations/workflows/${blueprintId}`);
      await expect(page.getByTestId("persona-skill-readiness")).toContainText(
        `${finance.name} does not offer ${skillName}`
      );
      await expect(page.getByRole("button", { name: "Turn on" })).toHaveCount(0);
      await expect(page.getByRole("switch", { name: /offering persona/ })).toHaveCount(0);

      // --- 2. Fix the persona; the band goes. ---
      await client.admin.attachSkillToPersona(finance.id, { skill_id: skill.id });
      await page.goto("/admin/automations/workflows");
      await expect(page.locator("tr", { hasText: blueprintName })).toBeVisible();
      await expect(row.getByTestId("persona-skill-readiness")).toHaveCount(0);
      const after = await client.admin.getBlueprint(blueprintId);
      expect(after.persona_skill_readiness).toEqual({ ready: true, issues: [] });
    } finally {
      if (blueprintId) await client.admin.deleteBlueprint(blueprintId).catch(() => {});
      for (const id of blockIds) await client.admin.deleteAutomationBlock(id).catch(() => {});
      if (skillId) await client.admin.deleteSkill(skillId).catch(() => {});
      if (financeId) await client.admin.deletePersona(financeId).catch(() => {});
      if (deps) {
        await client.admin.deletePersona(deps.persona.id).catch(() => {});
      }
      await deps?.cleanup();
    }
  });
});
