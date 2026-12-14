import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Authoring a service through the real admin portal and
 * backend: create (a draft, nothing published), save code as a new version,
 * secrets (write-only: the value is in no page and no API response), the network
 * allowlist and the Versions list. The e2e backend has no sandbox runner, so a
 * version's tools are never extracted: Publish stays disabled with its reason,
 * and Try it is covered by the backend tests with a fake runner. The `E2E `
 * display-name prefix puts a leftover in `globalTeardown.ts`'s mcp_servers sweep.
 */
test.describe("service authoring", () => {
  test("create, save a version, set a secret, allow a host", async ({ page }) => {
    const client = adminApiClient();
    const name = `E2E Service ${Date.now()}`;
    const secretValue = "sk-e2e-never-shown-9876";
    let serviceId: string | null = null;
    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/tools/services");
      await page.getByRole("button", { name: "New service" }).first().click();
      await expect(page).toHaveURL(/\/admin\/tools\/services\/new$/);
      await page.getByLabel("Name", { exact: true }).fill(name);
      await page.getByRole("button", { name: "Create service" }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/services\/[0-9a-f-]{36}$/);
      serviceId = page.url().split("/").pop() ?? null;

      // A draft: nothing is published, so employees cannot use it yet.
      await expect(page.getByTestId("service-publish-state")).toContainText("Not published");
      const created = await client.admin.getService(serviceId as string);
      expect(created.published_revision ?? null).toBeNull();

      // Save new code: version 2, still unpublished.
      const source = [
        "from collhive import tool",
        "",
        "@tool(read_only=True)",
        "def ping(context, q: str):",
        '    """Ping."""',
        '    return context.secrets["API_KEY"]',
        "",
      ].join("\n");
      await page.locator('[data-agent-id="service-source"]').fill(source);
      await page.getByRole("button", { name: /Save as new version/ }).click();
      await expect(page.getByText(/Saved as version 2/)).toBeVisible();
      const revisions = await client.admin.listServiceRevisions(serviceId as string);
      expect(revisions.map((r) => r.number).sort()).toEqual([1, 2]);
      expect((await client.admin.getService(serviceId as string)).source).toBe(source);
      await expect(page.getByRole("button", { name: "Publish", exact: true })).toBeDisabled();

      // Secrets: the code reads API_KEY, so it is listed as missing; set it.
      await page.goto(`/admin/tools/services/${serviceId}?tab=secrets`);
      await expect(page.getByTestId("service-secrets-missing")).toContainText("API_KEY");
      await page.getByRole("button", { name: "Set value for API_KEY" }).click();
      await page.getByLabel("New value for API_KEY").fill(secretValue);
      await page.getByRole("button", { name: /^Save/ }).first().click();
      await expect(page.getByRole("button", { name: "Replace value for API_KEY" })).toBeVisible();
      // Write-only: not in the page, not in the API.
      expect(await page.content()).not.toContain(secretValue);
      const secrets = await client.admin.listServiceSecrets(serviceId as string);
      expect(secrets.secrets.map((s) => s.name)).toEqual(["API_KEY"]);
      expect(secrets.missing).toEqual([]);
      expect(JSON.stringify(secrets)).not.toContain(secretValue);

      // Network allowlist: saved live, canonicalised by the server.
      await page.goto(`/admin/tools/services/${serviceId}?tab=network`);
      await page.getByLabel("Network allowlist").fill("Files.Example.com:445");
      await page.getByRole("button", { name: "Save network access" }).click();
      await expect
        .poll(async () => (await client.admin.getService(serviceId as string)).network_allowlist)
        .toEqual(["files.example.com:445"]);

      // Versions lists both, none published.
      await page.goto(`/admin/tools/services/${serviceId}?tab=versions`);
      await expect(page.getByText("v1", { exact: true })).toBeVisible();
      await expect(page.getByText("v2", { exact: true })).toBeVisible();
    } finally {
      if (serviceId) await client.admin.deleteService(serviceId).catch(() => {});
    }
  });
});
