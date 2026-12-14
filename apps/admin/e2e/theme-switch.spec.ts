import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The theme switch must persist across a reload with NO
 * flash: `data-theme` has to already be on `<html>` before React ever
 * hydrates, which only the inline bootstrap script (apps/admin/app/
 * layout.tsx, sourced from lib/theme.ts's themeInitScript) can guarantee —
 * a `useEffect` in a client component runs too late (after the first
 * paint). This spec proves the ACTUAL mechanism, not just the end state:
 *   1. the raw HTML the server sends back on reload already carries the
 *      literal inline `<script>` (so there's something to run before
 *      hydration at all — a regression that deleted the script from
 *      app/layout.tsx would still serve a page that LOOKS right once
 *      hydrated, but this assertion would catch it), and
 *   2. `data-theme="light"` is already on `document.documentElement` at
 *      `domcontentloaded` — which fires only after every synchronous
 *      script encountered during parsing has run, but well before
 *      Next.js's client bundle downloads and hydrates. Catching it this
 *      early is what rules out "React set it after mount" as the
 *      explanation.
 */
test.describe("theme switch persists with no flash on reload", () => {
  test('choosing Light, then reloading, carries data-theme="light" before hydration', async ({
    page,
  }) => {
    await loginAsDevAdmin(page);

    await page.getByRole("button", { name: "Light" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");

    // Capture the raw document response for the reload itself — proves the
    // bootstrap <script> ships in the SERVER'S html, not injected by some
    // other client-side effect.
    const [response] = await Promise.all([
      page.waitForResponse((r) => r.request().resourceType() === "document"),
      page.goto("/admin", { waitUntil: "domcontentloaded" }),
    ]);
    const html = await response.text();
    expect(html).toContain("collhive_admin_theme");
    expect(html).toContain('document.documentElement.setAttribute("data-theme"');

    // At domcontentloaded, Next's client bundle has not necessarily
    // hydrated yet — but every synchronous inline <script> the parser hit
    // already ran. If this is "light", the bootstrap script did it.
    const themeAtDomContentLoaded = await page.evaluate(() =>
      document.documentElement.getAttribute("data-theme")
    );
    expect(themeAtDomContentLoaded).toBe("light");

    // Sanity: the page still renders normally afterwards (hydration
    // completes, the switch UI reflects the persisted choice).
    await page.getByRole("heading", { name: "Overview" }).waitFor();
    await expect(page.getByRole("button", { name: "Light" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
  });

  test("choosing Dark persists too, and System returns to following the OS preference", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);

    await page.getByRole("button", { name: "Dark" }).click();
    await page.reload({ waitUntil: "domcontentloaded" });
    expect(await page.evaluate(() => document.documentElement.getAttribute("data-theme"))).toBe(
      "dark"
    );

    await page.getByRole("heading", { name: "Overview" }).waitFor();
    await page.getByRole("button", { name: "System" }).click();
    await page.reload({ waitUntil: "domcontentloaded" });
    expect(await page.evaluate(() => document.documentElement.getAttribute("data-theme"))).toBe(
      "system"
    );

    // "Follows the OS preference" means an emulated OS colour-scheme change
    // actually repaints the resolved colours LIVE, with no reload and no
    // further clicks — not merely that `data-theme` reads "system"
    // (asserting only the attribute would not notice if the
    // `@media (prefers-color-scheme: light)` block stopped applying).
    await page.emulateMedia({ colorScheme: "light" });
    await expect
      .poll(() =>
        page.evaluate(() =>
          getComputedStyle(document.documentElement).getPropertyValue("--color-ink").trim()
        )
      )
      .toBe("#f6f4ef");

    await page.emulateMedia({ colorScheme: "dark" });
    await expect
      .poll(() =>
        page.evaluate(() =>
          getComputedStyle(document.documentElement).getPropertyValue("--color-ink").trim()
        )
      )
      .toBe("#0d0f12");

    // data-theme itself never changes across either emulation — "system"
    // is the stored preference throughout; only the OS-level resolution of
    // it moves.
    expect(await page.evaluate(() => document.documentElement.getAttribute("data-theme"))).toBe(
      "system"
    );
  });
});
