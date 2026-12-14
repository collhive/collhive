import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * A skill's instructions in the admin
 * editor; the routing description is gone.
 *
 * Creates a skill through the real Skills page (the create form), filling
 * Description + Instructions, then proves both were persisted by the real
 * backend: read back over the REST API, and shown again in the edit panel
 * after a full page reload. The form has no "Routing description" field,
 * the stored skill carries none, and the list shows no "no routing
 * description" pill on a sibling created (via the API) with no text at all.
 */
test.describe("skill instructions (no routing description)", () => {
  test("create a skill with instructions in the admin; they persist across a reload", async ({
    page,
  }) => {
    const client = adminApiClient();
    const deps = await seedMinimalSkillDependencies(client);
    const stamp = Date.now();
    const skillName = `E2E skill-instructions Skill ${stamp}`;
    const bareSkillName = `E2E skill-instructions Bare Skill ${stamp}`;
    const instructions = `List every invoice with its due date. Report totals in USD. ${stamp}`;
    const description = `Questions about invoices and totals ${stamp}.`;
    const skillIds: string[] = [];

    try {
      const bare = await client.admin.createSkill({
        display_name: bareSkillName,
        persona_id: deps.persona.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e.bare", mutating: null }],
      });
      skillIds.push(bare.id);

      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/skills");

      // One flat skill list, "New skill" in the header.
      await page.locator('[data-agent-id="btn-create-skill"]').first().click();

      await page.getByLabel("Display name").fill(skillName);
      await expect(page.getByLabel("Routing description")).toHaveCount(0);
      await page.locator("#form-skill-description").fill(description);
      await page.getByLabel("Instructions").fill(instructions);

      await page.locator('[data-agent-id="skill-tools-add-server"]').selectOption(deps.server.id);
      await page
        .locator(`[data-agent-id="skill-tools-manual-add-input-${deps.server.id}"]`)
        .fill("e2e.invoices");
      await page
        .locator(`[data-agent-id="skill-tools-manual-add-submit-${deps.server.id}"]`)
        .click();
      await page.getByRole("button", { name: "Create", exact: true }).click();

      // Persisted by the real backend.
      await expect
        .poll(async () =>
          (await client.admin.listSkills()).some((s) => s.display_name === skillName)
        )
        .toBe(true);
      const created = (await client.admin.listSkills()).find((s) => s.display_name === skillName);
      if (!created) throw new Error(`skill "${skillName}" was not created`);
      skillIds.push(created.id);
      expect(created.instructions).toBe(instructions);
      expect(created.description).toBe(description);
      expect(created).not.toHaveProperty("routing_description");

      // Full reload: the edit panel shows the stored values again.
      await page.reload();
      await page.locator(`[data-agent-id="${created.id}"] button`).click();
      await expect(page.getByLabel("Instructions")).toHaveValue(instructions);
      await expect(page.locator("#form-skill-description")).toHaveValue(description);

      // No skill is flagged for a missing routing description any more.
      await expect(page.getByTestId(`skill-no-routing-description-${bare.id}`)).toHaveCount(0);
      await expect(page.getByText("no routing description")).toHaveCount(0);
    } finally {
      for (const id of skillIds) await client.admin.deleteSkill(id).catch(() => {});
      await deps.cleanup();
    }
  });
});
