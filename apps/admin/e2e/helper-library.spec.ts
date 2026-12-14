import { hkdfSync, randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The helper library on the admin environment page, through the
 * real backend and the real admin portal: the two limit fields (saved, and a
 * value the server refuses placed under its input), and the Helpers section
 * (every user's helpers with owner, persona and size, the code of one, and
 * Delete in a ConfirmModal). The model's own tools and the session copy need a
 * live sandbox and are covered by the backend integration tests; here the
 * helper rows are seeded by SQL, with the code encrypted exactly as the
 * service does (pgcrypto, the owner's HKDF-derived key under the dev default
 * master key the e2e backend runs with). Cleans up in `finally`; the `E2E `
 * prefix puts a leftover in `globalTeardown.ts`'s sweep.
 */
const MASTER_KEY = "dev-message-encryption-key-change-in-prod";

function userKey(userId: string): string {
  const salt = Buffer.from(userId.replaceAll("-", ""), "hex");
  return Buffer.from(
    hkdfSync("sha256", MASTER_KEY, salt, "collhive-conversation-content", 32)
  ).toString("hex");
}

test.describe("helper library", () => {
  test("set the limits, read a helper's code and delete it", async ({ page }) => {
    const client = adminApiClient();
    const name = `E2E Helpers ${Date.now()}`;
    const userId = randomUUID();
    const personaId = randomUUID();
    const helperId = randomUUID();
    const code = 'print("E2E-HELPER-CODE")';
    let environmentId: string | null = null;

    try {
      const env = await client.admin.createExecutionEnvironment({ display_name: name });
      environmentId = env.id;
      psql(
        `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
          `VALUES ('${userId}', 'e2e-helper-library-${Date.now()}@collhive.local', 'E2E Helper Owner', 'e2e:${userId}', 'user', true);`
      );
      psql(`INSERT INTO personas (id, name) VALUES ('${personaId}', 'E2E Helper Persona');`);
      psql(
        `INSERT INTO environment_helpers (id, user_id, persona_id, environment_id, name, description, content, byte_size) ` +
          `VALUES ('${helperId}', '${userId}', '${personaId}', '${env.id}', 'parse_dxf.py', 'Parse a DXF into JSON', ` +
          `pgp_sym_encrypt_bytea(convert_to('${code}', 'UTF8'), '${userKey(userId)}'), ${code.length});`
      );

      await loginAsDevAdmin(page);
      await page.goto(`/admin/tools/environments/${env.id}`);
      await expect(page.getByRole("heading", { name: "Edit environment" })).toBeVisible();

      // The limits: defaults, a client-side range check, then a save.
      const count = page.getByLabel("Helpers per user", { exact: true });
      const size = page.getByLabel("Helper size (bytes)", { exact: true });
      await expect(count).toHaveValue("20");
      await expect(size).toHaveValue("65536");
      await count.fill("0");
      await page.getByRole("button", { name: "Save", exact: true }).click();
      await expect(page.getByText("Enter a whole number from 1 to 100.")).toBeVisible();
      await count.fill("5");
      await size.fill("4096");
      await page.getByRole("button", { name: "Save", exact: true }).click();
      await expect(page.getByText("Unsaved changes")).toBeHidden();
      const saved = await client.admin.getExecutionEnvironment(env.id);
      expect([saved.helper_max_count, saved.helper_max_bytes]).toEqual([5, 4096]);

      // The Helpers section.
      const section = page.getByTestId("environment-helpers");
      const row = section.getByRole("row").filter({ hasText: "parse_dxf.py" });
      await expect(row).toContainText("E2E Helper Owner");
      await expect(row).toContainText("E2E Helper Persona");
      await expect(row).toContainText("Parse a DXF into JSON");
      await expect(row).toContainText("Never");
      await row.getByRole("button", { name: /^View the code of/ }).click();
      await expect(section.getByTestId("helper-code")).toHaveText(code);

      await row.getByRole("button", { name: /^Delete parse_dxf.py/ }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toContainText("E2E Helper Owner");
      await dialog.getByRole("button", { name: "Delete", exact: true }).click();
      await expect(section.getByText("No helpers saved yet.")).toBeVisible();
      expect(await client.admin.listEnvironmentHelpers(env.id)).toEqual([]);
    } finally {
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
      psql(`DELETE FROM personas WHERE id = '${personaId}';`);
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    }
  });
});
