import fs from "node:fs";
import path from "node:path";
import { expect, type Page, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * On a phone-sized screen every Studio page fits its column: the document and the main
 * column never scroll sideways, the page header's actions never cover its title, and a
 * wide table scrolls inside its own frame. The 48px rails stay; the page column is about
 * 290px wide at 390px. A button, link or field that an `overflow: hidden` box cuts off
 * fails too: only a box that scrolls or pans on purpose (`data-scroll-x`) may hold
 * controls past the column's edge. Every route with a page file is either visited here or
 * named in `SKIPPED`; the last test compares that list with the files on disk. Dynamic
 * routes are visited with a seeded service, block, workflow and environment.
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

// Routes not visited, and why.
const SKIPPED: Record<string, string> = {
  "/": "redirects into /admin",
  "/auth/callback": "outside the Studio shell (sign-in return)",
  "/admin/login": "outside the Studio shell",
  "/admin/setup/[token]": "outside the Studio shell",
  "/admin/[...catchAll]": "the not-found page",
  "/admin/gallery": "a development-only page of primitives, 404 in production",
  "/admin/tools/environments/sandboxes/[sessionId]": "needs a running sandbox session",
  "/admin/tools/mcp-servers/local/[id]/edit": "needs a local MCP server, which is parked",
};

// Dynamic routes visited with seeded data.
const DYNAMIC_ROUTES = [
  "/admin/tools/services/[id]",
  "/admin/tools/environments/[id]",
  "/admin/automations/blocks/[id]/edit",
  "/admin/automations/workflows/[id]",
];

const LONG = "a-very-long-unbroken-identifier-that-would-widen-any-column-if-it-could";
const LONG_TITLE = "of a deliberately long title that people do write in practice";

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
    const interactive =
      'button, a[href], input:not([type="hidden"]), select, textarea, [role="tab"]';
    const label = (el: Element) =>
      `${el.tagName.toLowerCase()}.${String(el.className).slice(0, 40)}`;
    // A box that scrolls sideways on purpose: marked data-scroll-x AND really scrolling
    // (computed overflow-x auto or scroll) - a mark on a clipping box excuses nothing - or a
    // pannable canvas (data-pan).
    const intended = (el: Element) =>
      el.hasAttribute("data-pan") ||
      (el.hasAttribute("data-scroll-x") &&
        ["auto", "scroll"].includes(getComputedStyle(el).overflowX));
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
      // A control cut off by an overflow-hidden box is unreachable: no clipping ancestor
      // excuses it, only a box that scrolls or pans on purpose.
      if (el.matches(interactive) && r.width > 0 && r.height > 0) {
        let excused = false;
        for (let a: Element | null = el; a && a !== main; a = a.parentElement) {
          const c = getComputedStyle(a);
          if (c.position === "fixed" || c.display === "none" || c.visibility === "hidden")
            excused = true;
          if (a !== el && intended(a)) excused = true;
          if (excused) break;
        }
        if (!excused && (r.right > mainRect.right + 1 || r.left < mainRect.left - 1)) {
          wide.push(`clipped control ${label(el)} "${(el.textContent ?? "").trim().slice(0, 20)}"`);
        }
      }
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
  const blueprintRoute = () => dynamic.find((r) => r.includes("/workflows/")) as string;

  test.beforeAll(async () => {
    const client = adminApiClient();
    const stamp = Date.now();
    const service = await client.admin.createService({
      display_name: `E2E ${LONG} ${stamp}`,
      runtime: "python",
    });
    cleanups.push(async () => {
      await client.admin.deleteService(service.id).catch(() => {});
    });
    dynamic.push(`/admin/tools/services/${service.id}`);
    for (let i = 0; i < 3; i++) {
      const s = await client.admin.createService({
        display_name: `E2E Narrow Service ${i} ${stamp}`,
        runtime: "python",
      });
      cleanups.push(async () => {
        await client.admin.deleteService(s.id).catch(() => {});
      });
    }
    // Users with long emails and names make the Users table wide.
    const token = String(stamp);
    for (let i = 0; i < 3; i++) {
      psql(
        `INSERT INTO users (id, email, display_name, sso_subject, role, active) VALUES ` +
          `(gen_random_uuid(), 'e2e-narrow-${i}-${LONG}-${token}@collhive.local', 'E2E Narrow ${LONG} ${i}', 'e2e:narrow-${token}-${i}', 'user', true);`
      );
    }
    cleanups.push(() => {
      psql(`DELETE FROM users WHERE sso_subject LIKE 'e2e:narrow-${token}-%';`);
    });
    // Audit rows with a long tool name.
    psql(
      `INSERT INTO audit_tool_calls (id, user_id, user_role, mcp_tool, status, timestamp) ` +
        `SELECT gen_random_uuid(), u.id, 'user', 'narrow_${LONG}_' || g, 'success', now() - (g || ' minutes')::interval ` +
        `FROM generate_series(1, 5) g, (SELECT id FROM users WHERE sso_subject = 'e2e:narrow-${token}-0') u;`
    );
    cleanups.push(() => {
      psql(`DELETE FROM audit_tool_calls WHERE mcp_tool LIKE 'narrow_${LONG}_%';`);
    });

    // A persona to connect, so the Users personas search has something to list.
    const deps = await seedMinimalSkillDependencies(client);
    const persona = await client.admin.createPersona({
      name: `E2E Narrow Persona ${stamp}`,
      models: [{ model_id: deps.model.id }],
      prompt: "You are a narrow-screen test persona.",
    });
    cleanups.push(async () => {
      await client.admin.deletePersona(persona.id).catch(() => {});
      await deps.cleanup();
    });

    // An environment (its page renders without a build), a block, and a blueprint with a
    // small graph for the composer.
    const env = await client.admin.createExecutionEnvironment({
      display_name: `E2E Narrow Environment ${stamp}`,
    });
    cleanups.push(async () => {
      await client.admin.deleteExecutionEnvironment(env.id).catch(() => {});
    });
    dynamic.push(`/admin/tools/environments/${env.id}`);
    const trigger = await client.admin.createAutomationBlock({
      kind: "trigger",
      subtype: "scheduled",
      display_name: `E2E Narrow Trigger ${stamp}`,
    });
    const action = await client.admin.createAutomationBlock({
      kind: "action",
      subtype: "ai_step",
      display_name: `E2E Narrow Action ${stamp}`,
      config: { prompt_template: "Say hello." },
      source: "free_prompt",
    });
    const delivery = await client.admin.createAutomationBlock({
      kind: "delivery",
      subtype: "chat",
      display_name: `E2E Narrow Delivery ${stamp}`,
    });
    const blueprint = await client.admin.createBlueprint({
      display_name: `E2E Narrow Blueprint ${LONG_TITLE} ${stamp}`,
    });
    cleanups.push(async () => {
      await client.admin.deleteBlueprint(blueprint.id).catch(() => {});
      for (const b of [trigger, action, delivery]) {
        await client.admin.deleteAutomationBlock(b.id).catch(() => {});
      }
    });
    const [t, a, d] = [crypto.randomUUID(), crypto.randomUUID(), crypto.randomUUID()];
    await client.admin.saveBlueprintGraph(blueprint.id, {
      steps: [
        {
          id: t,
          block_id: trigger.id,
          role: "trigger",
          position: 0,
          params: { interval_seconds: 3600 },
        },
        { id: a, block_id: action.id, role: "action", position: 0, params: {} },
        { id: d, block_id: delivery.id, role: "delivery", position: 1, params: {} },
      ],
      edges: [
        { from_step_id: t, to_step_id: a, outcome_key: null },
        { from_step_id: a, to_step_id: d, outcome_key: null },
      ],
      paths: [],
      version: blueprint.updated_at,
    });
    dynamic.push(`/admin/automations/workflows/${blueprint.id}`);
    dynamic.push(`/admin/automations/blocks/${action.id}/edit`);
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

  test("seeded dynamic pages fit", async ({ page }) => {
    for (const route of dynamic) {
      await page.goto(route);
      await page.locator("main").waitFor();
      await page.waitForTimeout(1200);
      await assertFits(page, route);
    }
  });

  // Fixed-position popovers follow their anchor; the browser scrolling a frame a few pixels
  // to show a focused input must not close the list.
  async function openUserPersonasSearch(page: Page) {
    await page.goto("/admin/users");
    const kebab = page.getByRole("button", { name: /Actions for E2E Narrow .* 0$/ }).first();
    await expect(kebab).toBeVisible();
    await kebab.click();
    await page.locator('[data-agent-id^="user-personas-"]').first().click();
    const search = page.locator('[data-agent-id^="user-persona-select-"]').first();
    await search.click();
    return search;
  }

  test("Users: the personas search list stays open in an overflowing frame at 390", async ({
    page,
  }) => {
    const search = await openUserPersonasSearch(page);
    const frame = page.getByTestId("data-table-frame").first();
    expect(await frame.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
    await page.waitForTimeout(600);
    await expect(search).toBeFocused();
    await expect(page.getByRole("listbox")).toBeVisible();
  });

  test("Users: the personas search list stays open at 1280 with the Assistant open", async ({
    page,
  }) => {
    await page.evaluate(() => {
      localStorage.setItem("admin_assistant_collapsed", "0");
      localStorage.setItem("admin_nav_collapsed", "0");
    });
    await page.setViewportSize({ width: 1280, height: 800 });
    await openUserPersonasSearch(page);
    await page.waitForTimeout(600);
    await expect(page.getByRole("listbox")).toBeVisible();
  });

  // The composer toolbar is shared with the employee web chat: at ordinary desktop widths
  // its controls sit on the title's row, they do not wrap onto a second one.
  for (const [width, assistantOpen] of [
    [1024, false],
    [1280, true],
    [1280, false],
    [1440, true],
    [1440, false],
  ] as const) {
    test(`composer toolbar is one row at ${width} (Assistant ${assistantOpen ? "open" : "collapsed"})`, async ({
      page,
    }) => {
      await page.evaluate((open) => {
        localStorage.setItem("admin_assistant_collapsed", open ? "0" : "1");
        localStorage.setItem("admin_nav_collapsed", "0");
      }, assistantOpen);
      await page.setViewportSize({ width, height: 800 });
      await page.goto(blueprintRoute());
      const save = page.locator("[data-automation-composer-save]");
      await expect(save).toBeVisible();
      const title = page.locator("main").getByText(/^E2E Narrow Blueprint /);
      const [s, t] = [await save.boundingBox(), await title.first().boundingBox()];
      expect(s).not.toBeNull();
      expect(t).not.toBeNull();
      if (s && t) {
        expect(Math.abs(s.y + s.height / 2 - (t.y + t.height / 2))).toBeLessThan(8);
      }
      // Master's toolbar was a single 48px row; it still is.
      const bar = await page.getByTestId("automation-composer-toolbar").boundingBox();
      expect(bar?.height ?? 999).toBeLessThanOrEqual(52);
    });
  }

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

  test("every route with a page file is visited or named in the skip list", () => {
    const appDir = path.join(__dirname, "..", "app");
    const found: string[] = [];
    const walk = (dir: string) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) walk(full);
        else if (entry.name === "page.tsx") {
          const rel = path.relative(appDir, path.dirname(full)).split(path.sep).join("/");
          found.push(rel === "" ? "/" : `/${rel}`);
        }
      }
    };
    walk(appDir);
    const covered = new Set([...STATIC_ROUTES, ...DYNAMIC_ROUTES, ...Object.keys(SKIPPED)]);
    expect(found.filter((r) => !covered.has(r))).toEqual([]);
    expect([...covered].filter((r) => !found.includes(r))).toEqual([]);
  });
});
