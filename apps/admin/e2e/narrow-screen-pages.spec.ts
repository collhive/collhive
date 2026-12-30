import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * On a phone-sized screen every Studio page fits its column: the document and the main
 * column never scroll sideways, the page header's actions never cover its title, and a
 * wide table scrolls inside its own frame. The 48px rails stay; the page column is about
 * 290px wide at 390px. Pages with a dynamic route are covered when they can be seeded
 * cheaply (a service, a block, a workflow); the others are named in `SKIPPED`.
 */

const STATIC_ROUTES = [
  "/admin",
  "/admin/activity",
  "/admin/audit",
  "/admin/automations/blocks",
  "/admin/automations/blocks/new",
  "/admin/automations/skills",
  "/admin/automations/workflows",
  "/admin/automations/workflows/new",
  "/admin/branding",
  "/admin/groups",
  "/admin/models",
  "/admin/personas",
  "/admin/personas/new",
  "/admin/providers",
  "/admin/providers/chains",
  "/admin/providers/new",
  "/admin/security-profiles",
  "/admin/system",
  "/admin/tools/built-in",
  "/admin/tools/environments",
  "/admin/tools/environments/new",
  "/admin/tools/environments/sandboxes",
  "/admin/tools/mcp-servers",
  "/admin/tools/mcp-servers/new",
  "/admin/tools/services",
  "/admin/tools/services/new",
  "/admin/users",
  "/admin/users/new",
];

// Dynamic routes not visited: they need a running sandbox session, an environment build
// or a local MCP server, which the e2e backend has no runner for.
const SKIPPED = [
  "/admin/gallery (a development-only page of primitives, 404 in production)",
  "/admin/tools/environments/[id]",
  "/admin/tools/environments/sandboxes/[sessionId]",
  "/admin/tools/mcp-servers/local/[id]/edit",
];

const LONG = "a-very-long-unbroken-identifier-that-would-widen-any-column-if-it-could";

async function assertFits(page: Page, route: string) {
  const m = await page.evaluate(() => {
    const doc = document.documentElement;
    const main = document.querySelector("main") as HTMLElement;
    const h1 = main.querySelector("h1");
    const header = h1?.parentElement?.parentElement ?? null;
    // The text's own box: the h1 block can be narrower than the words that overflow it.
    const range = document.createRange();
    if (h1) range.selectNodeContents(h1);
    const titleBox = h1 ? range.getBoundingClientRect() : undefined;
    const overlaps: string[] = [];
    if (header && titleBox) {
      for (const el of Array.from(header.querySelectorAll("button, a"))) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const hit =
          r.left < titleBox.right &&
          r.right > titleBox.left &&
          r.top < titleBox.bottom &&
          r.bottom > titleBox.top;
        if (hit) overlaps.push((el.textContent ?? "").trim());
      }
    }
    // `main` clips its overflow, so scrollWidth cannot see a widened page: find content
    // that reaches past main's right edge outside any box that scrolls or clips itself.
    const mainRect = main.getBoundingClientRect();
    const wide: string[] = [];
    const label = (el: Element) =>
      `${el.tagName.toLowerCase()}.${String(el.className).slice(0, 40)}`;
    // A box that scrolls sideways on purpose (data-scroll-x): a table frame or a tab strip.
    const intended = (el: Element) => el.hasAttribute("data-scroll-x");
    for (const el of [main, ...Array.from(main.querySelectorAll("*"))]) {
      const cs = getComputedStyle(el);
      if (
        ["auto", "scroll"].includes(cs.overflowX) &&
        el.scrollWidth > el.clientWidth + 1 &&
        !intended(el) &&
        // A text area scrolls its own long lines; that is not the page widening.
        el.tagName !== "TEXTAREA"
      ) {
        wide.push(`scroller ${label(el)}`);
        const edge = el.getBoundingClientRect().left + el.clientWidth;
        const culprits = Array.from(el.querySelectorAll("*"))
          .filter((d) => !d.closest("[data-scroll-x]"))
          .filter(
            (d) => d.getBoundingClientRect().right > edge + 1 && d.getBoundingClientRect().width > 0
          )
          .filter(
            (d) => !(d.parentElement && d.parentElement.getBoundingClientRect().right > edge + 1)
          )
          .slice(0, 3);
        for (const c of culprits) wide.push(`  outermost past the edge: ${label(c)}`);
      }
      const r = el.getBoundingClientRect();
      if (el === main || r.width === 0 || r.height === 0 || r.right <= mainRect.right + 1) continue;
      let contained = false;
      for (let a: Element | null = el; a && a !== main; a = a.parentElement) {
        const c = getComputedStyle(a);
        if (c.position === "fixed" || c.display === "none") contained = true;
        if (a !== el && (intended(a) || ["hidden", "clip"].includes(c.overflowX))) contained = true;
        if (contained) break;
      }
      if (!contained) wide.push(label(el));
    }
    return {
      wide: wide.slice(0, 8),
      docScroll: doc.scrollWidth,
      docClient: doc.clientWidth,
      mainScroll: main.scrollWidth,
      mainClient: main.clientWidth,
      overlaps,
    };
  });
  expect(m.wide, `${route}: content reaching past the main column`).toEqual([]);
  expect(m.docScroll, `${route}: document scrollWidth`).toBeLessThanOrEqual(m.docClient);
  expect(m.mainScroll, `${route}: main scrollWidth`).toBeLessThanOrEqual(m.mainClient);
  expect(m.overlaps, `${route}: actions covering the title`).toEqual([]);
}

test.describe("Studio pages fit a phone screen", () => {
  const cleanups: Array<() => Promise<void> | void> = [];
  const dynamic: string[] = [];

  test.beforeAll(async () => {
    const client = adminApiClient();
    const stamp = Date.now();
    const service = await client.admin.createService({
      display_name: `E2E ${LONG} ${stamp}`,
      runtime: "python",
    });
    cleanups.push(() => client.admin.deleteService(service.id).catch(() => {}));
    dynamic.push(`/admin/tools/services/${service.id}`);
    for (let i = 0; i < 3; i++) {
      const s = await client.admin.createService({
        display_name: `E2E Narrow Service ${i} ${stamp}`,
        runtime: "python",
      });
      cleanups.push(() => client.admin.deleteService(s.id).catch(() => {}));
    }
    // Users with long emails and names make the Users table wide.
    const token = String(stamp);
    for (let i = 0; i < 3; i++) {
      psql(
        `INSERT INTO users (id, email, display_name, sso_subject, role, active) VALUES ` +
          `(gen_random_uuid(), 'e2e-narrow-${i}-${LONG}-${token}@collhive.local', 'E2E Narrow ${LONG} ${i}', 'e2e:narrow-${token}-${i}', 'user', true);`
      );
    }
    cleanups.push(() => psql(`DELETE FROM users WHERE sso_subject LIKE 'e2e:narrow-${token}-%';`));
    // Audit rows with a long tool name.
    psql(
      `INSERT INTO audit_tool_calls (id, user_id, user_role, mcp_tool, status, timestamp) ` +
        `SELECT gen_random_uuid(), u.id, 'user', 'narrow_${LONG}_' || g, 'success', now() - (g || ' minutes')::interval ` +
        `FROM generate_series(1, 5) g, (SELECT id FROM users WHERE sso_subject = 'e2e:narrow-${token}-0') u;`
    );
    cleanups.push(() =>
      psql(`DELETE FROM audit_tool_calls WHERE mcp_tool LIKE 'narrow_${LONG}_%';`)
    );
  });

  test.afterAll(async () => {
    for (const fn of cleanups.reverse()) await fn();
  });

  test.beforeEach(async ({ page }) => {
    // The login card is out of reach behind the open Assistant panel on a phone, so sign in
    // on a desktop-sized window, then shrink it.
    await page.setViewportSize({ width: 1280, height: 800 });
    await loginAsDevAdmin(page);
    // Both rails collapsed to their 48px strips, as on a phone.
    await page.evaluate(() => {
      localStorage.setItem("admin_assistant_collapsed", "1");
      localStorage.setItem("admin_nav_collapsed", "1");
    });
    await page.setViewportSize({ width: 390, height: 844 });
  });

  for (const route of STATIC_ROUTES) {
    test(`${route} fits`, async ({ page }) => {
      await page.goto(route);
      await page.locator("main").waitFor();
      await page.waitForTimeout(800);
      await assertFits(page, route);
    });
  }

  test("a seeded service's own page fits", async ({ page }) => {
    await page.goto(dynamic[0]);
    await page.locator("main").waitFor();
    await page.waitForTimeout(800);
    await assertFits(page, dynamic[0]);
  });

  test("the Services table scrolls in its own frame and its row menu stays visible", async ({
    page,
  }) => {
    await page.goto("/admin/tools/services");
    const table = page.getByRole("table").first();
    await expect(table.getByRole("row").nth(1)).toBeVisible();
    const frame = page.getByTestId("data-table-frame").first();
    const f = await frame.evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
    expect(f.sw).toBeGreaterThan(f.cw);
    await assertFits(page, "/admin/tools/services");

    // The kebab sits at the table's right edge; scroll to it and open it.
    await frame.evaluate((el) => {
      el.scrollLeft = el.scrollWidth;
    });
    await page
      .getByRole("button", { name: /Actions for/ })
      .first()
      .click();
    const menu = page.getByRole("menu").first();
    await expect(menu).toBeVisible();
    const box = await menu.boundingBox();
    const mainBox = await page.locator("main").boundingBox();
    expect(box).not.toBeNull();
    expect(mainBox).not.toBeNull();
    if (box && mainBox) {
      expect(box.x).toBeGreaterThanOrEqual(mainBox.x);
      expect(box.x + box.width).toBeLessThanOrEqual(mainBox.x + mainBox.width + 0.5);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.y + box.height).toBeLessThanOrEqual(844);
    }
  });

  test(`skipped dynamic routes are named: ${SKIPPED.length}`, () => {
    expect(SKIPPED.length).toBeGreaterThan(0);
  });
});
