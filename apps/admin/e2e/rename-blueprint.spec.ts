import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Rename in the admin blueprint library: the row menu's Rename opens a
 * dialog that says who it reaches, saves through the real PATCH, shows the new name in the
 * row and keeps it after a reload. `E2E ` prefix on the names (globalTeardown's sweep);
 * cleanup in a `finally`.
 */
test.describe("admin library: Rename a blueprint", () => {
  test("row menu -> Rename -> inline band -> the row, the API and a reload show the new name", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    const before = `E2E rename-blueprint Digest ${stamp}`;
    const after = `E2E rename-blueprint Weekly ${stamp}`;
    let blueprintId: string | undefined;
    try {
      blueprintId = (await client.admin.createBlueprint({ display_name: before })).id;
      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/workflows");

      await page.getByRole("button", { name: `Actions for ${before}` }).click();
      await page.getByRole("menuitem", { name: "Rename" }).click();
      const band = page.getByTestId("rename-blueprint-band");
      await expect(band).toBeVisible();
      await expect(page.getByRole("dialog")).toHaveCount(0);
      await expect(band).toContainText("every employee who has not given it a name of their own");
      // Nothing to save until the name changes.
      await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled();

      await band.getByLabel("Name").fill(`  ${after}  `);
      await page.getByRole("button", { name: "Save", exact: true }).click();
      await expect(band).toHaveCount(0);
      await expect(page.getByText(after, { exact: true })).toBeVisible();
      await expect(page.getByText(before, { exact: true })).toHaveCount(0);

      const stored = (await client.admin.listBlueprints()).find((b) => b.id === blueprintId);
      expect(stored?.display_name).toBe(after);

      await page.reload();
      await expect(page.getByText(after, { exact: true })).toBeVisible();
    } finally {
      if (blueprintId) await client.admin.deleteBlueprint(blueprintId).catch(() => {});
    }
  });
});
