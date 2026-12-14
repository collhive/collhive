import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The Activity page: a nav item right under Overview that is
 * the active one on /admin/activity, the totals strip from the live
 * `GET /api/admin/platform/activity`, and - on an idle environment - the empty
 * turns state. View only: no action on any row.
 */
test.describe("the Activity page", () => {
  test("an admin opens Activity from the nav and sees the totals and an idle turns table", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);

    await page.locator('[data-agent-id="nav-activity"]').click();
    await expect(page).toHaveURL(/\/admin\/activity$/);
    await expect(page.getByRole("heading", { name: "Activity" })).toBeVisible();

    const totals = page.getByTestId("activity-totals");
    await expect(totals).toBeVisible({ timeout: 20000 });
    await expect(page.getByTestId("total-connections")).toContainText(/\d+ \/ \d+/);
    await expect(page.getByTestId("total-queued")).toContainText("0");
    await expect(page.getByText("No chat turns are running or queued.")).toBeVisible();

    // The connections list is collapsed until opened, with its count in the header.
    const connections = page.getByTestId("activity-connections");
    await expect(connections).toContainText(/Connections \(\d+\)/);
    await expect(connections.getByRole("table")).toHaveCount(0);
    await connections.getByRole("button", { name: "Expand section" }).click();
    await expect(connections.getByRole("table")).toBeVisible();

    await expect(page.getByTestId("activity-updated")).toContainText("Updated");
  });
});
