import { expect, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The admin shell's frame is viewport-tall and the document never
 * scrolls, so the nav and main panel can't be carried off screen.
 *
 * Root cause: an `sr-only` (position:absolute) live region in
 * OrderedListEditor had no positioned ancestor, so it was placed against the
 * page, below the viewport in a long form, growing the document. The frame
 * being `position: relative` makes it the containing block instead. The
 * checks read scroll geometry (headless Chromium hides scrollbars) and try
 * to scroll the root the way the wheel, scrollIntoView and find-in-page do.
 */

async function assertFrameStays(page: import("@playwright/test").Page) {
  const m = await page.evaluate(() => {
    const doc = document.scrollingElement as HTMLElement;
    const before = { sh: doc.scrollHeight, ih: window.innerHeight };
    window.scrollTo(0, 5000);
    const buttons = Array.from(document.querySelectorAll("main button"));
    buttons[buttons.length - 1]?.scrollIntoView({ block: "center" });
    return {
      ...before,
      scrollTop: doc.scrollTop,
      asideTop: (document.querySelector("aside") as HTMLElement).getBoundingClientRect().top,
    };
  });
  expect(m.sh).toBeLessThanOrEqual(m.ih);
  expect(m.scrollTop).toBe(0);
  expect(m.asideTop).toBe(0);
}

test.describe("the admin document does not scroll", () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 700 });
    await loginAsDevAdmin(page);
  });

  for (const route of ["/admin/models", "/admin/personas/new"]) {
    test(`${route} (long form with an ordered-list editor)`, async ({ page }) => {
      await page.goto(route);
      await expect(page.locator("main button").first()).toBeVisible();
      await page.waitForTimeout(500);
      await assertFrameStays(page);
    });
  }

  test("an absolutely positioned element far below, inside main, cannot extend the document", async ({
    page,
  }) => {
    await page.goto("/admin/users");
    await expect(page.locator("main button").first()).toBeVisible();
    await page.evaluate(() => {
      const el = document.createElement("span");
      el.style.cssText = "position:absolute;top:3000px;width:1px;height:1px";
      document.querySelector("main")?.appendChild(el);
    });
    await assertFrameStays(page);
  });

  test("the login card on a short viewport scrolls inside the main column", async ({ page }) => {
    await page.context().clearCookies();
    await page.setViewportSize({ width: 1280, height: 200 });
    await page.goto("/admin/login");
    const signIn = page.getByRole("button", { name: "Sign in", exact: true });
    await signIn.scrollIntoViewIfNeeded();
    await expect(signIn).toBeInViewport();
    const m = await page.evaluate(() => ({
      sh: (document.scrollingElement as HTMLElement).scrollHeight,
      ih: window.innerHeight,
      mainScrolled: (document.querySelector("main") as HTMLElement).scrollTop > 0,
    }));
    expect(m.sh).toBeLessThanOrEqual(m.ih);
    expect(m.mainScrolled).toBe(true);
  });
});
