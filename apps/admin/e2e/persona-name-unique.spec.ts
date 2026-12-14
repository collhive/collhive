import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Case-insensitive uniqueness on `personas.name`: the 409 shown
 * inline in the persona edit `InlinePanel`, no dialog, panel stays open.
 * Seeds via the REST API (fast, deterministic — mirrors personas.spec.ts),
 * drives the real UI for the part this harness exists to catch: a real
 * 409 response from a real running backend rendering inline, not a mock.
 *
 * Naming convention: `E2E ` prefix on every display_name (see
 * docs/claude-roles/CLAUDE-CODER.md "e2e (admin portal)" — the globalTeardown sweep relies
 * on it). Cleanup runs in a `finally`, seeded from inside the `try`.
 */
test.describe("admin Personas: renaming to a colliding name shows a 409 inline, no dialog", () => {
  test("editing a persona's name to a case-variant of another persona's name shows the 409 inline in the InlinePanel; the panel stays open and nothing is renamed", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let personaA: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;
    let personaB: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;

    try {
      deps = await seedMinimalSkillDependencies(client);
      const stamp = Date.now();
      personaA = await client.admin.createPersona({
        name: `E2E Finance ${stamp}`,
        models: [{ model_id: deps.model.id }],
      });
      personaB = await client.admin.createPersona({
        name: `E2E Sales Ops ${stamp}`,
        models: [{ model_id: deps.model.id }],
      });

      await loginAsDevAdmin(page);

      // Open persona B's Edit panel and rename it to a case-variant of
      // persona A's name.
      await page.goto(`/admin/personas?persona=${personaB.id}`);
      await page.getByRole("button", { name: `Actions for ${personaB.name}` }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();

      const nameInput = page.getByLabel("Name");
      await expect(nameInput).toHaveValue(personaB.name);
      await nameInput.fill(personaA.name.toUpperCase());
      await page.getByRole("button", { name: "Save" }).click();

      // The 409's message (naming the colliding persona) renders inline —
      // no dialog anywhere on the page.
      await expect(page.getByText(/already exists/i)).toBeVisible();
      await expect(page.locator('[role="dialog"]')).toHaveCount(0);

      // The panel stayed open (Save didn't close it) and nothing changed
      // server-side — persona B still has its original name.
      await expect(nameInput).toBeVisible();
      const reread = await client.admin.getPersona(personaB.id);
      expect(reread.name).toBe(personaB.name);
    } finally {
      if (personaA) await client.admin.deletePersona(personaA.id).catch(() => {});
      if (personaB) await client.admin.deletePersona(personaB.id).catch(() => {});
      await deps?.cleanup();
    }
  });
});
