import { expect, type Page, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The employee web chat's theme contract (rewritten from an
 * earlier spec that pinned this app dark; the file keeps its name
 * so its history stays readable).
 *
 * The web chat has its own System / Dark / Light preference
 * (localStorage `collhive_web_theme`) and the same inline bootstrap script the
 * admin portal has (`apps/web/src/app/layout.tsx`, built by
 * `@collhive/brand/theme`'s `buildThemeInitScript`):
 *   - a stored choice wins over the OS preference;
 *   - "system" follows the OS (`tokens.css`'s `prefers-color-scheme` block,
 *     scoped to the LITERAL `data-theme="system"` — still the earlier
 *     scoping, now opted into by this app too);
 *   - NO stored choice means "system" (decision 2026-10-08);
 *   - `data-theme` is on <html> before first paint — before <body> even
 *     exists — so a reload never flashes the wrong theme.
 *
 * What "light"/"dark" means here is the painted result, not only the
 * attribute: the `--color-ink` ground token and `document.body`'s computed
 * background (`globals.css` paints body with `var(--color-ink)`).
 */

const DARK_INK = "#0d0f12";
const DARK_BODY = "rgb(13, 15, 18)";
const LIGHT_INK = "#f6f4ef";
const LIGHT_BODY = "rgb(246, 244, 239)";

async function painted(page: Page) {
  return page.evaluate(() => ({
    dataTheme: document.documentElement.getAttribute("data-theme"),
    ink: getComputedStyle(document.documentElement).getPropertyValue("--color-ink").trim(),
    bodyBg: getComputedStyle(document.body).backgroundColor,
  }));
}

/** Stores a web-chat theme choice the way the settings menu does, then
 * reloads so the bootstrap script reads it. */
async function storeChoice(page: Page, theme: "dark" | "light") {
  await page.goto("/login");
  await page.evaluate((t) => localStorage.setItem("collhive_web_theme", t), theme);
  await page.reload();
}

test.describe("no stored choice means system: the web chat follows the OS", () => {
  test.describe("OS light", () => {
    test.use({ colorScheme: "light" });

    test("renders light", async ({ page }) => {
      await page.goto("/login");
      expect(await painted(page)).toEqual({
        dataTheme: "system",
        ink: LIGHT_INK,
        bodyBg: LIGHT_BODY,
      });
    });
  });

  test.describe("OS dark", () => {
    test.use({ colorScheme: "dark" });

    test("renders dark", async ({ page }) => {
      await page.goto("/login");
      expect(await painted(page)).toEqual({
        dataTheme: "system",
        ink: DARK_INK,
        bodyBg: DARK_BODY,
      });
    });
  });
});

test.describe("a stored choice wins over the OS", () => {
  test.describe("OS light", () => {
    test.use({ colorScheme: "light" });

    test("stored dark renders dark", async ({ page }) => {
      await storeChoice(page, "dark");
      expect(await painted(page)).toEqual({ dataTheme: "dark", ink: DARK_INK, bodyBg: DARK_BODY });
    });
  });

  test.describe("OS dark", () => {
    test.use({ colorScheme: "dark" });

    test("stored light renders light", async ({ page }) => {
      await storeChoice(page, "light");
      expect(await painted(page)).toEqual({
        dataTheme: "light",
        ink: LIGHT_INK,
        bodyBg: LIGHT_BODY,
      });
    });
  });
});

test.describe("data-theme is set before first paint", () => {
  test.use({ colorScheme: "dark" });

  test("the server's HTML carries the bootstrap script, and data-theme is on <html> before <body> exists", async ({
    page,
  }) => {
    await storeChoice(page, "light");

    // Runs before any of the page's own scripts: record data-theme at the
    // moment the parser creates <body>. Nothing can paint before <body>, so a
    // value here proves the theme was decided before the first frame — not
    // by React after hydration.
    await page.addInitScript(() => {
      const w = window as unknown as { __themeAtBody?: string | null };
      const observer = new MutationObserver(() => {
        if (document.body) {
          w.__themeAtBody = document.documentElement.getAttribute("data-theme");
          observer.disconnect();
        }
      });
      observer.observe(document, { childList: true, subtree: true });
    });

    const [response] = await Promise.all([
      page.waitForResponse((r) => r.request().resourceType() === "document"),
      page.goto("/login", { waitUntil: "domcontentloaded" }),
    ]);
    const html = await response.text();
    const head = html.slice(0, html.indexOf("<body"));
    expect(head).toContain('"collhive_web_theme"');
    expect(head).toContain('document.documentElement.setAttribute("data-theme"');
    expect(head).not.toContain("collhive_admin_theme");

    expect(
      await page.evaluate(() => (window as unknown as { __themeAtBody?: string }).__themeAtBody)
    ).toBe("light");
  });
});

test.describe("the settings menu's Theme group", () => {
  test.use({ colorScheme: "dark" });

  test("choosing Light applies it at once and survives a reload; System returns to the OS", async ({
    page,
  }) => {
    await loginAsDevAdmin(page);

    await page.getByRole("button", { name: "Dev Admin" }).click();
    const menu = page.getByRole("menu", { name: "Settings" });
    const group = menu.getByRole("group", { name: "Theme" });
    await expect(group.getByRole("menuitemradio")).toHaveCount(3);
    await expect(group.getByRole("menuitemradio", { name: "System" })).toHaveAttribute(
      "aria-checked",
      "true"
    );

    await group.getByRole("menuitemradio", { name: "Light" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    expect((await painted(page)).bodyBg).toBe(LIGHT_BODY);

    await page.reload({ waitUntil: "domcontentloaded" });
    expect(await page.evaluate(() => document.documentElement.getAttribute("data-theme"))).toBe(
      "light"
    );

    await page.getByRole("button", { name: "Dev Admin" }).click();
    await expect(
      page.getByRole("menu", { name: "Settings" }).getByRole("menuitemradio", { name: "Light" })
    ).toHaveAttribute("aria-checked", "true");
    await page
      .getByRole("menu", { name: "Settings" })
      .getByRole("menuitemradio", { name: "System" })
      .click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "system");
    // OS is dark in this block, so System paints dark again.
    await expect.poll(async () => (await painted(page)).bodyBg).toBe(DARK_BODY);
  });
});
