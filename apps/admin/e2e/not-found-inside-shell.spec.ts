import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * An unmatched `/admin/*` URL must be a real 404 that renders inside
 * the admin shell (sidebar + not-found copy + a way back), not a bare page
 * outside the layout.
 *
 * The STATUS half was `test.fixme` while the bug was open: `app/admin/
 * layout.tsx` was a `"use client"` component, so the shell flushed before
 * `notFound()` (thrown by app/admin/[...catchAll]/page.tsx, a nested
 * Server Component) could set the response status, and the route returned
 * HTTP 200 instead of 404. Fixed by splitting the layout into a plain
 * Server Component (app/admin/layout.tsx) that delegates all interactive
 * chrome to a client `AdminShell` (app/admin/_components/AdminShell.tsx) —
 * see that file's header comment for the full diagnosis. This is the
 * harness's second live catch on this same route tree (the first was
 * the earlier rendering-inside-the-shell half, proven by the test right
 * above this one) — re-run against the pre-fix client-component layout
 * (e.g. `git stash` this repo's) to see it fail on the status
 * assertion.
 */
test.describe("unmatched /admin/* renders inside the admin shell", () => {
  test.beforeEach(async ({ page }) => {
    await loginAsDevAdmin(page);
  });

  test("renders the admin sidebar and the not-found copy with a working link back", async ({
    page,
  }) => {
    await page.goto("/admin/definitely-not-a-page");

    // Sidebar present — proves this rendered INSIDE app/admin/layout.tsx,
    // not as a bare 404 outside it (the pre- shape: root 404, no nav).
    // `exact: true` because the not-found page's own "Back to Overview"
    // link would otherwise also match a substring "Overview" name.
    await expect(page.getByRole("link", { name: "Overview", exact: true })).toBeVisible();

    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Back to Overview" })).toBeVisible();
  });

  test("returns HTTP 404, not 200", async ({ page }) => {
    const response = await page.goto("/admin/definitely-not-a-page");
    expect(response?.status()).toBe(404);
  });
});
