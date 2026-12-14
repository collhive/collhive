import { expect, test } from "@playwright/test";
import { seedFailedTurnRow } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

// A failed turn's audit row names what the turn was doing, and the Event
// Details panel is a labelled view instead of raw JSON with nulls.
test.describe("Audit: a failed turn's row and curated Event Details", () => {
  test("the row shows the persona, the error code and the failed tool's server; the panel has its sections", async ({
    page,
  }) => {
    const seed = await seedFailedTurnRow();
    try {
      await loginAsDevAdmin(page);
      await page.goto(`/admin/audit?q=${seed.tool}`);
      const table = page.getByRole("table", { name: "Employee tool calls" });
      const row = table.locator("tbody tr", { hasText: seed.tool });

      // Action: the persona (no skill), the error code, the tool. System: the server.
      await expect(row.getByText(seed.persona)).toBeVisible();
      await expect(row.getByText("tool_error")).toBeVisible();
      await expect(row.getByText(seed.tool)).toBeVisible();
      await expect(row.getByText(seed.server)).toBeVisible();

      await row.getByText(seed.persona).click();
      const panel = page.getByRole("region", { name: "Event Details" });
      for (const heading of ["What", "Outcome", "Models and cost", "Links"]) {
        await expect(panel.getByRole("heading", { name: heading })).toBeVisible();
      }
      await expect(panel.getByText("Tool call", { exact: true })).toBeVisible();
      await expect(panel.getByText("McpCallError", { exact: true })).toBeVisible();
      await expect(panel.getByText("1,200 in / 30 out")).toBeVisible();
      await expect(panel.getByText("≈ $0.001 (partial)")).toBeVisible();
      // Nothing that is null is shown, and the raw object is behind a disclosure.
      await expect(panel.getByText("Skill", { exact: true })).toHaveCount(0);
      await expect(panel.getByText("null", { exact: true })).toBeHidden();
      await panel.getByText("Raw", { exact: true }).click();
      await expect(panel.getByText(/"error_code": "tool_error"/)).toBeVisible();

      // The turn's trace is one click away.
      await panel.getByRole("button", { name: "Show trace" }).click();
      await expect(panel.getByText(/2\. turn_error/)).toBeVisible();
    } finally {
      await seed.cleanup();
    }
  });
});
