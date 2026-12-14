import http from "node:http";
import type { AddressInfo } from "node:net";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * "Refresh from provider", end to end against the real backend
 * and a mocked provider (an OpenRouter-shaped model list served from this
 * process): the saved model's row menu opens the diff (current vs the
 * provider's value), nothing is written until Apply, an unticked field stays
 * untouched, and the applied values show on the model afterwards.
 * `E2E ` prefix on what the spec creates; the provider is deleted in a
 * `finally`.
 */
test.describe("Providers → Models: Refresh from provider", () => {
  test("shows the diff, writes only the ticked fields on Apply", async ({ page }) => {
    const client = adminApiClient();
    const providerName = `e2e-refresh-from-provider-provider-${Date.now()}`;
    const identifier = `e2e-refresh-from-provider-model-${Date.now()}`;
    let providerId: string | null = null;

    const server = http.createServer((req, res) => {
      if (req.method === "GET" && req.url === "/v1/models") {
        res.setHeader("Content-Type", "application/json");
        res.end(
          JSON.stringify({
            data: [
              {
                id: identifier,
                context_length: 131072,
                top_provider: { max_completion_tokens: 8192 },
                pricing: { prompt: "0.000002", completion: "0.000006" },
              },
            ],
          })
        );
        return;
      }
      res.statusCode = 404;
      res.end();
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as AddressInfo).port;

    try {
      const provider = await client.admin.createProvider({
        name: providerName,
        kind: "openai_compatible",
        base_url: `http://127.0.0.1:${port}/v1`,
        api_key: "e2e-fake-key-not-real",
      });
      providerId = provider.id;
      const model = await client.admin.createModel(provider.id, {
        model_identifier: identifier,
        display_name: "E2E refresh-from-provider Model",
        context_window: 4000,
      });

      await loginAsDevAdmin(page);
      await page.goto("/admin/providers");
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();

      await page
        .getByRole("button", { name: "Actions for E2E refresh-from-provider Model" })
        .click();
      await page.getByRole("menuitem", { name: "Refresh from provider" }).click();

      // The diff: field, current, the provider's value. Nothing written yet.
      // It opens inside the model's edit band, above the tab strip.
      const band = page.getByRole("region", { name: "Inline editor" });
      const panel = band.getByRole("region", { name: "Refresh from provider" });
      await expect(panel.getByText("Context window")).toBeVisible();
      await expect(band.getByRole("tablist")).toBeVisible();
      await expect(panel.getByText("4000")).toBeVisible();
      await expect(panel.getByText("131072")).toBeVisible();
      await expect(panel.getByText("0.002")).toBeVisible();
      const before = (await client.admin.listModels(provider.id)).find((m) => m.id === model.id);
      expect(before?.context_window).toBe(4000);
      expect(before?.max_output_tokens).toBeNull();

      // Untick Max output tokens; apply the other three.
      await panel
        .getByRole("checkbox", { name: new RegExp(`Max output tokens to ${identifier}`) })
        .uncheck();
      await panel.getByRole("button", { name: "Apply 3 changes" }).click();
      // The band stays open on the saved values; the panel closes.
      await expect(panel).toHaveCount(0);
      await expect(band).toBeVisible();
      await band.getByRole("tab", { name: /^Limits/ }).click();
      await expect(band.getByLabel("Context Window (optional)")).toHaveValue("131072");

      const after = (await client.admin.listModels(provider.id)).find((m) => m.id === model.id);
      expect(after?.context_window).toBe(131072);
      expect(Number(after?.cost_per_1k_input_tokens)).toBeCloseTo(0.002);
      expect(Number(after?.cost_per_1k_output_tokens)).toBeCloseTo(0.006);
      expect(after?.max_output_tokens).toBeNull(); // unticked: untouched
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });
});
