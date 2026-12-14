import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * A model's optional "Max tool result size", end to end against
 * the real backend: the field starts empty (automatic), is validated as typed,
 * saves from the edit band and survives a reload, the server's own refusal (a
 * value at or above the context window's character equivalent) shows under the
 * input, and emptying the field clears it back to automatic. `E2E ` prefix on
 * the entities the spec creates; the provider is deleted in a `finally`.
 */
test.describe("Providers → Models: Max tool result size", () => {
  test("saves, refuses past the context window and clears back to automatic", async ({ page }) => {
    const client = adminApiClient();
    const providerName = `e2e-tool-result-size-provider-${Date.now()}`;
    let providerId: string | null = null;

    try {
      const provider = await client.admin.createProvider({
        name: providerName,
        kind: "openai_compatible",
        base_url: "https://example.invalid/v1",
        api_key: "e2e-fake-key-not-real",
      });
      providerId = provider.id;
      const model = await client.admin.createModel(provider.id, {
        model_identifier: `e2e-tool-result-size-model-${Date.now()}`,
        display_name: "E2E tool-result-size Model",
        context_window: 2000, // 2,000 tokens = about 8,000 characters
      });
      expect(model.max_tool_result_chars).toBeNull();

      await loginAsDevAdmin(page);
      await page.goto("/admin/providers");
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await expect(page.getByRole("heading", { name: providerName })).toBeVisible();

      await page.getByRole("button", { name: "Actions for E2E tool-result-size Model" }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      const band = page.getByRole("region", { name: "Inline editor" });
      // The model editor is in tabs: the limits are on "Limits & cost".
      await band.getByRole("tab", { name: /^Limits/ }).click();
      const field = band.getByLabel("Max tool result size (optional)");
      await expect(field).toHaveValue("");
      await expect(
        band.getByText(/Empty = automatic: 5% of the model's context window/)
      ).toBeVisible();

      // Validated as typed: Save is held back.
      await field.fill("500");
      await expect(
        band.getByText(
          "Enter a whole number from 1,024 to 4,194,304, or leave it empty for automatic."
        )
      ).toBeVisible();
      await expect(band.getByRole("button", { name: "Save" })).toBeDisabled();

      // The server's own refusal (at or above the window's character equivalent).
      await field.fill("9000");
      await band.getByRole("button", { name: "Save" }).click();
      await expect(band.locator("#form-model-max-tool-result-chars-error")).toContainText(
        "must be smaller than the model's context window"
      );
      expect(
        (await client.admin.listModels(provider.id)).find((m) => m.id === model.id)
          ?.max_tool_result_chars
      ).toBeNull();

      // A good value saves and survives a reload.
      await field.fill("6000");
      await band.getByRole("button", { name: "Save" }).click();
      await expect(band).toHaveCount(0);
      expect(
        (await client.admin.listModels(provider.id)).find((m) => m.id === model.id)
          ?.max_tool_result_chars
      ).toBe(6000);
      await page.reload();
      await page.locator('div[role="button"]').filter({ hasText: providerName }).click();
      await page.getByRole("button", { name: "Actions for E2E tool-result-size Model" }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      const reopened = page.getByRole("region", { name: "Inline editor" });
      await reopened.getByRole("tab", { name: /^Limits/ }).click();
      await expect(reopened.getByLabel("Max tool result size (optional)")).toHaveValue("6000");

      // Emptying it clears the limit back to automatic.
      await reopened.getByLabel("Max tool result size (optional)").fill("");
      await reopened.getByRole("button", { name: "Save" }).click();
      await expect(reopened).toHaveCount(0);
      expect(
        (await client.admin.listModels(provider.id)).find((m) => m.id === model.id)
          ?.max_tool_result_chars
      ).toBeNull();
    } finally {
      if (providerId) await client.admin.deleteProvider(providerId).catch(() => {});
    }
  });

  test("the Built-in tab lists read_more as always on, with no settings", async ({ page }) => {
    await loginAsDevAdmin(page);
    await page.goto("/admin/tools/built-in");
    const row = page.locator('[data-agent-id="builtin-always-on-read_more"]');
    await expect(row).toBeVisible();
    await expect(row).toContainText(
      "Always on — offered automatically when a tool result was cut or compacted"
    );
    // No settings controls: the only button is the Input schema disclosure.
    await expect(row.getByRole("button")).toHaveCount(1);
    await expect(row.getByRole("button", { name: /Input schema/ })).toBeVisible();
    await expect(row.getByRole("spinbutton")).toHaveCount(0);
  });
});
