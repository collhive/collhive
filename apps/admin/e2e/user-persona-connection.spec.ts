import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * An admin connects a user to a persona on the
 * real Users page, and that user's employee persona picker shows it.
 *
 * Seeds via the REST API (a persona, a local `role: "user"` account),
 * drives the real admin UI for the connection itself (the
 * row's kebab -> "Personas" -> the InlinePanel's searchable select ->
 * Connect), then signs the user in on the real employee web app in a
 * SEPARATE browser context and asserts the persona is in the real
 * `PersonaSelector`. Connections are the only access mechanism (there are no roles tables), so the persona is there because
 * of the connection.
 *
 * `E2E_WEB_URL` as in `admin-users.spec.ts` (defaults to :3001).
 * Naming: `E2E ` / `e2e-` prefixes for the globalTeardown sweep; cleanup in
 * a `finally`, seeded from inside the `try`.
 */
const CHAT_BASE_URL = process.env.E2E_WEB_URL ?? "http://localhost:3001";

test.describe("admin connects a user to a persona; the user's picker shows it", () => {
  test("connecting on the Users page makes the persona appear in that employee's picker", async ({
    page,
    browser,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const email = `e2e-user-persona-connection-${stamp}@example.com`;
    const password = "a-long-enough-e2e-password-connection";
    const personaName = `E2E Connected ${stamp}`;
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let personaId: string | null = null;
    let userId: string | null = null;

    try {
      deps = await seedMinimalSkillDependencies(client);
      const persona = await client.admin.createPersona({
        name: personaName,
        models: [{ model_id: deps.model.id }],
        prompt: "You are the connected persona.",
      });
      personaId = persona.id;
      const created = await client.admin.createUser({
        email,
        display_name: `E2E user-persona-connection User ${stamp}`,
        role: "user",
      });
      userId = created.user.id;
      const token = created.setup_link.split("/setup/")[1];

      // ---- the admin connects the user to the persona, inline ----
      await loginAsDevAdmin(page);
      await page.goto("/admin/users");
      // Narrow the list to this user — it sorts by name, so it may be off
      // page 1 (the old `?created=<id>` deep link is gone).
      await page.getByLabel("Search users").fill(email);
      const row = page.locator(`[data-agent-id="${userId}"]`).first();
      await expect(row).toBeVisible();
      await row
        .getByRole("button", { name: `Actions for E2E user-persona-connection User ${stamp}` })
        .click();
      await page.locator(`[data-agent-id="user-personas-${userId}"]`).first().click();

      const panel = page.getByRole("region", {
        name: `Personas for E2E user-persona-connection User ${stamp}`,
      });
      await expect(panel).toBeVisible();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await expect(panel.getByText("Not connected to any persona yet.")).toBeVisible();

      const select = panel.getByRole("combobox");
      await select.click();
      await select.fill(`Connected ${stamp}`);
      await panel.getByRole("option", { name: personaName }).click();
      await panel.getByRole("button", { name: "Connect" }).click();
      await expect(panel.getByRole("button", { name: `Disconnect ${personaName}` })).toBeVisible();

      const connections = await client.admin.listUserPersonas(userId);
      expect(connections.map((c) => c.persona_id)).toEqual([personaId]);

      // ---- the employee signs in on the web app; the picker shows it ----
      const employeeContext = await browser.newContext();
      try {
        const employeePage = await employeeContext.newPage();
        await employeePage.goto(`${CHAT_BASE_URL}/setup/${token}`);
        await employeePage.getByLabel("New password").fill(password);
        await employeePage.getByLabel("Confirm password").fill(password);
        await employeePage.getByRole("button", { name: "Set password" }).click();
        await employeePage.getByRole("link", { name: "Go to sign in" }).click();
        await employeePage.getByLabel("Email").fill(email);
        await employeePage.getByLabel("Password", { exact: true }).fill(password);
        await employeePage.getByRole("button", { name: "Sign in", exact: true }).click();

        await employeePage.getByPlaceholder("Message…").waitFor();
        const picker = employeePage.getByTestId("persona-selector");
        await expect(picker.getByRole("button", { name: personaName })).toBeVisible();
      } finally {
        await employeeContext.close();
      }
    } finally {
      if (userId) await client.admin.deleteUser(userId).catch(() => {});
      if (personaId) await client.admin.deletePersona(personaId).catch(() => {});
      await deps?.cleanup();
    }
  });
});
