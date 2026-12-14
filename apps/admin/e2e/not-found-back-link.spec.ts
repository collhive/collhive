import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The not-found page's "Back to Overview" link must actually route
 * back to a working `/admin` with the dashboard rendered, not just be
 * present in the markup. Before the fix, `apps/admin` had no
 * `not-found.tsx` at all, so an unmatched `/admin/*` URL rendered outside
 * the admin layout with no link back whatsoever — see that build's absence
 * of ANY "Back to Overview" affordance, which is what this test detects.
 */
test.describe("not-found page's route back", () => {
  test.beforeEach(async ({ page }) => {
    await loginAsDevAdmin(page);
  });

  test("clicking Back to Overview lands on /admin with the dashboard rendered", async ({
    page,
  }) => {
    await page.goto("/admin/definitely-not-a-page");
    await page.getByRole("link", { name: "Back to Overview" }).click();

    await expect(page).toHaveURL(/\/admin\/?$/);
    await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
  });
});
