import { expect, type Page, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Decision 2026-10-20 — the Built-in tab of the Tools section,
 * end to end against the real backend: the code-defined tools are listed with
 * the "Attach to a persona" hint, a persona attaches the built-in server from
 * its "Servers & tools" panel, the download tool's size limit is validated
 * inline and saved (and survives a reload), and the server cannot be edited
 * or deleted (only disabled).
 *
 * The built-in server is seeded at boot; the spec restores the limit to the
 * default and detaches in a `finally`. `E2E ` prefix on every entity the spec
 * creates (the globalTeardown sweep relies on it).
 */

async function openServersPanel(page: Page, personaId: string, personaName: string) {
  await page.getByRole("button", { name: `Actions for ${personaName}` }).click();
  await page.locator(`[data-agent-id="persona-servers-${personaId}"]`).click();
  await expect(page.getByText(`Servers & tools for ${personaName}`)).toBeVisible();
}

test.describe("Tools → Built-in", () => {
  test("lists the tool, attaches the server to a persona and saves the size limit", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      const persona = deps.persona;
      const builtin = await client.admin.getBuiltinTools();

      await loginAsDevAdmin(page);

      // 1. The tab is in the Tools strip and lists the tool with its hint.
      await page.goto("/admin/tools/mcp-servers");
      await page.getByRole("link", { name: "Built-in" }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/built-in$/);
      await expect(page.getByText("download_file", { exact: true })).toBeVisible();
      await expect(page.getByText(/Attach to a persona to make it available\./)).toBeVisible();
      await expect(page.getByText("Enabled", { exact: true })).toBeVisible();

      // 2. Attach the built-in server to a persona like any server.
      await page.goto(`/admin/personas?persona=${persona.id}`);
      await openServersPanel(page, persona.id, persona.name);
      const serverRow = page.locator(
        `[data-agent-id="attachable-server-row-${builtin.server_id}"]`
      );
      await expect(serverRow).toContainText("Built-in");
      await serverRow.locator(`[data-agent-id="btn-attach-server-${builtin.server_id}"]`).click();
      // An attach saves the explicit list of the server's current tools; the
      // row shows the count once the save landed, so read the API only then.
      await expect(serverRow).toContainText(/Built-in · \d+ of \d+ tools/);
      const attached = (await client.admin.listPersonaServers(persona.id))[0].tool_names;
      expect(attached).toContain("download_file");
      expect(attached).toEqual(expect.arrayContaining(builtin.tools.map((t) => t.name)));
      await expect(serverRow).toContainText(
        `Built-in · ${attached?.length} of ${attached?.length} tools`
      );

      // 2b. Each tool card has an Input schema disclosure, closed by default
      //showing the schema the model sees.
      await page.goto("/admin/tools/built-in");
      const card = page.getByRole("region", { name: "download_file" });
      const schemaToggle = card.getByRole("button", { name: "Input schema" });
      await expect(schemaToggle).toHaveAttribute("aria-expanded", "false");
      await expect(card.locator("pre")).toHaveCount(0);
      await schemaToggle.click();
      await expect(schemaToggle).toHaveAttribute("aria-expanded", "true");
      await expect(card.locator("pre")).toContainText('"type": "object"');

      // 3. The tab now counts the persona.
      await page.goto("/admin/tools/built-in");
      await expect(page.getByTestId("builtin-tool-persona-count-download_file")).toHaveText(
        "Used by 1 persona"
      );

      // 4. The size limit: validated inline, saved, still there after a reload.
      const limit = page.getByLabel("Maximum file size (MB)");
      await expect(limit).toHaveValue("25");
      await limit.fill("65");
      await expect(page.getByText("Enter a whole number from 1 to 64.")).toBeVisible();
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
      await limit.fill("40");
      await page.getByRole("button", { name: "Save" }).click();
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
      await page.reload();
      await expect(page.getByLabel("Maximum file size (MB)")).toHaveValue("40");
      const stored = await client.admin.getBuiltinTools();
      expect(stored.tools[0].settings).toEqual({ max_file_mb: 40 });

      // 5. The MCP servers page no longer lists the built-in server;
      // the server itself still cannot be deleted.
      await page.goto("/admin/tools/mcp-servers");
      await expect(page.getByRole("table")).toBeVisible();
      await expect(page.getByText(builtin.display_name, { exact: true })).toHaveCount(0);
      await expect(client.admin.deleteMcpServer(builtin.server_id)).rejects.toMatchObject({
        status: 409,
      });
    } finally {
      await client.admin.updateBuiltinToolSettings("download_file", { max_file_mb: 25 });
      await deps?.cleanup();
    }
  });
});
