import { expect, test } from "@playwright/test";
import { seedAuditSearchRows } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

// The Employee Tool Calls tab searches the whole log on the server.
test.describe("Audit: server-side tool-call search", () => {
  test("finds a call older than the newest 100 by tool name; the filters survive a reload", async ({
    page,
  }) => {
    const seed = await seedAuditSearchRows(120);
    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/audit");
      const table = page.getByRole("table", { name: "Employee tool calls" });
      await expect(table).toBeVisible();

      // Past the first page of 100: the needle is not on screen yet.
      await expect(table.getByText(seed.needleTool)).toHaveCount(0);

      await page.getByLabel("Search audit events").fill(seed.needleTool);
      await expect(table.getByText(seed.needleTool)).toBeVisible();
      await expect(table.getByText(`filler_${seed.token}`)).toHaveCount(0);
      await expect(page).toHaveURL(new RegExp(`q=${seed.needleTool}`));

      // Filters combine: the needle is an error call.
      await page.getByLabel("Filter by status").selectOption("error");
      await expect(table.getByText(seed.needleTool)).toBeVisible();
      await expect(page).toHaveURL(/status=error/);

      await page.reload();
      await expect(page.getByLabel("Search audit events")).toHaveValue(seed.needleTool);
      await expect(page.getByLabel("Filter by status")).toHaveValue("error");
      await expect(table.getByText(seed.needleTool)).toBeVisible();

      // The 45-day-old call is outside the default 30 days.
      await page.getByLabel("Search audit events").fill(seed.oldTool);
      await expect(page.getByText("No events found.")).toBeVisible();
    } finally {
      await seed.cleanup();
    }
  });

  test("Load more pages through the log, and a range over 90 days is refused in the page", async ({
    page,
  }) => {
    const seed = await seedAuditSearchRows(120);
    try {
      await loginAsDevAdmin(page);
      await page.goto(`/admin/audit?q=filler_${seed.token}`);
      const table = page.getByRole("table", { name: "Employee tool calls" });
      await expect(table.locator("tbody tr")).toHaveCount(100);
      await page.getByRole("button", { name: "Load more" }).click();
      await expect(table.locator("tbody tr")).toHaveCount(120);
      await expect(page.getByRole("button", { name: "Load more" })).toHaveCount(0);

      const from = new Date(Date.now() - 120 * 86_400_000).toISOString().slice(0, 10);
      await page.getByLabel("From date").fill(from);
      await expect(page.getByText(/limited to 90 days/)).toBeVisible();
    } finally {
      await seed.cleanup();
    }
  });
});
