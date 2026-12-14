import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Migrated onto the DataTable/InlinePanel Personas page — the admin Personas surface, end to
 * end. Seeds via the REST API (fast, deterministic), drives the real UI
 * for the part this harness exists to catch (real router, real running
 * backend): a created persona's row actually renders on the table, the
 * "Attach skills" `InlinePanel` actually shows the "also in"/"used by"
 * fact for a skill shared across personas, and its Detach button actually
 * detaches (replacing the old detail pane's own
 * hover-to-detach list — see UX.md).
 *
 * Naming convention: `E2E ` prefix on every display_name (see
 * docs/claude-roles/CLAUDE-CODER.md "e2e (admin portal)" — the globalTeardown sweep relies
 * on it). Cleanup runs in a `finally`, seeded from inside the `try`.
 */
test.describe("admin Personas: create, list render, and the Attach-skills panel's also-in/Detach", () => {
  test("a persona created via the API renders its row; the Attach-skills panel shows 'also in'/'used by' and a working Detach", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let skill: Awaited<ReturnType<typeof client.admin.createSkill>> | undefined;
    let personaA: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;
    let personaB: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;
    let personaC: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;

    try {
      deps = await seedMinimalSkillDependencies(client);
      skill = await client.admin.createSkill({
        display_name: `E2E Shared Skill ${Date.now()}`,
        // Attached to the seed persona at creation (the optional
        // `persona_id`) — a third persona offering it, alongside A and B.
        persona_id: deps.persona.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_shared_tool" }],
      });
      personaA = await client.admin.createPersona({
        name: `E2E Sales Ops ${Date.now()}`,
        models: [{ model_id: deps.model.id }],
      });
      personaB = await client.admin.createPersona({
        name: `E2E Finance ${Date.now()}`,
        models: [{ model_id: deps.model.id }],
      });
      personaC = await client.admin.createPersona({
        name: `E2E Studio ${Date.now()}`,
        models: [{ model_id: deps.model.id }],
      });

      await loginAsDevAdmin(page);

      // Row renders for a persona created purely via the API — the real
      // page fetching real data, not a mock. `?persona=<id>` (the create
      // route's own redirect target) scrolls it into view.
      await page.goto(`/admin/personas?persona=${personaA.id}`);
      const row = page.locator(`[data-agent-id="${personaA.id}"]`);
      await expect(row).toBeVisible();
      await expect(row).toContainText(personaA.name);

      // Attach the shared skill to A and B via the API (exercising the
      // write path this UI drives, without depending on click sequencing
      // for the seed) — C is left WITHOUT it, so its own Attach-skills
      // panel is the one that can show a real "used by" line.
      await client.admin.attachSkillToPersona(personaA.id, { skill_id: skill.id });
      await client.admin.attachSkillToPersona(personaB.id, { skill_id: skill.id });

      // The shared skill was created with `persona_id: deps.persona.id`,
      // so the seed persona offers it too.
      const autoPersona = deps.persona;

      // C never had the skill attached — its Attach-skills panel must
      // show the "used by" fact naming A, B, and the seed persona, and
      // the row itself must still be selectable (unattached).
      await page.goto(`/admin/personas?persona=${personaC.id}`);
      await page.getByRole("button", { name: `Actions for ${personaC.name}` }).click();
      await page.getByRole("menuitem", { name: "Attach skills" }).click();
      const rowC = page.locator(`[data-agent-id="attachable-skill-row-${skill.id}"]`);
      await expect(rowC).toBeVisible();
      await expect(rowC).toContainText("used by");
      await expect(rowC).toContainText(personaA.name);
      await expect(rowC).toContainText(personaB.name);
      await expect(rowC).toContainText(autoPersona.name);

      // A already has the skill attached — its own Attach-skills panel
      // shows "also in" (B + the seed persona, never A's own name) and a
      // working Detach button (a deliberate deviation from the design's static
      // "already attached" marker).
      await page.goto(`/admin/personas?persona=${personaA.id}`);
      await page.getByRole("button", { name: `Actions for ${personaA.name}` }).click();
      await page.getByRole("menuitem", { name: "Attach skills" }).click();
      const rowA = page.locator(`[data-agent-id="attachable-skill-row-${skill.id}"]`);
      await expect(rowA).toBeVisible();
      await expect(rowA).toContainText("also in");
      await expect(rowA).toContainText(personaB.name);
      await expect(rowA).toContainText(autoPersona.name);
      expect(await rowA.innerText()).not.toContain(personaA.name);

      const detachBtn = page.locator(`[data-agent-id="btn-detach-skill-${skill.id}"]`);
      await expect(detachBtn).toBeVisible();
      await detachBtn.click();
      // The row for skill re-renders
      // as "not attached" once the detach completes — its own status
      // line drops "also in" (A no longer has it) and gains "used by"
      // (B + the seed persona still do). This one assertion is what actually
      // proves the detach landed; two prior assertions here (the row's
      // own data-agent-id unchanged, and the search box still visible)
      // were tautological — removed rather than kept as padding.
      await expect(rowA).toContainText("used by");
    } finally {
      if (personaA) await client.admin.deletePersona(personaA.id).catch(() => {});
      if (personaB) await client.admin.deletePersona(personaB.id).catch(() => {});
      if (personaC) await client.admin.deletePersona(personaC.id).catch(() => {});
      if (skill) await client.admin.deleteSkill(skill.id).catch(() => {});
      await deps?.cleanup();
    }
  });
});
