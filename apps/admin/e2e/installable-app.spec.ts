import { expect, type Page, test } from "@playwright/test";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Studio as an installable app, in the production build `make e2e` runs: the manifest and
 * install files are public and well formed, the service worker registers and controls the
 * page, it caches only hashed static assets and the offline page (never an API response or
 * a page) while Studio's pages are opened, a failed navigation shows the offline page, and
 * signing out deletes its caches along with the stored token.
 */

/** Every URL in every cache the worker made, as `path` + `search`. */
async function cachedPaths(page: Page): Promise<string[]> {
  return page.evaluate(async () => {
    const out: string[] = [];
    for (const name of await caches.keys()) {
      const cache = await caches.open(name);
      for (const req of await cache.keys()) {
        const url = new URL(req.url);
        out.push(url.pathname + url.search);
      }
    }
    return out;
  });
}

test.describe("install files are public and valid", () => {
  test("the manifest, worker, offline page and icons are served", async ({ request }) => {
    const manifestResponse = await request.get("/manifest.webmanifest");
    expect(manifestResponse.status()).toBe(200);
    const manifest = await manifestResponse.json();
    expect(manifest).toMatchObject({
      name: "CollHive Studio",
      short_name: "Studio",
      start_url: "/admin",
      // /auth/callback, the sign-in return, is outside /admin and must stay in the app.
      scope: "/",
      display: "standalone",
    });
    expect(manifest.icons.length).toBeGreaterThanOrEqual(3);

    const worker = await request.get("/sw.js?v=e2e");
    expect(worker.status()).toBe(200);
    expect(worker.headers()["cache-control"]).toContain("no-cache");
    expect(worker.headers()["content-type"]).toContain("javascript");

    const offline = await request.get("/offline.html");
    expect(offline.status()).toBe(200);
    expect(await offline.text()).toContain("CollHive Studio is offline");

    for (const icon of manifest.icons as { src: string; type: string }[]) {
      const res = await request.get(icon.src);
      expect(res.status(), icon.src).toBe(200);
      expect(res.headers()["content-type"]).toContain(icon.type);
    }
  });
});

test.describe("the service worker keeps no user data", () => {
  test("registers, controls the page, caches only static assets and the offline page, shows the offline page, and sign-out clears its caches", async ({
    page,
    context,
  }) => {
    await loginAsDevAdmin(page);

    // The worker registers and, after a reload, controls the page.
    await page.evaluate(() => navigator.serviceWorker.ready.then(() => undefined));
    await page.reload();
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);

    // Open Studio's pages: API reads, HTML and a WebSocket go straight to the network.
    for (const path of ["/admin/personas", "/admin/providers", "/admin/groups", "/admin"]) {
      await page.goto(path);
      await expect(page.getByRole("navigation").first()).toBeVisible();
    }

    const paths = await cachedPaths(page);
    expect(paths).toContain("/offline.html");
    expect(paths.some((p) => p.startsWith("/_next/static/"))).toBe(true);
    for (const path of paths) {
      expect(path === "/offline.html" || path.startsWith("/_next/static/"), path).toBe(true);
    }
    expect(paths.some((p) => p.startsWith("/api/"))).toBe(false);

    // Offline: a navigation shows the offline page.
    await context.setOffline(true);
    await page.goto("/admin/personas", { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { name: "CollHive Studio is offline" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
    await context.setOffline(false);

    // Sign out: the stored token and the worker's caches go; the worker stays registered.
    await page.goto("/admin");
    await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
    const cachesBefore = await page.evaluate(() => caches.keys());
    expect(cachesBefore.length).toBeGreaterThan(0);
    await page.evaluate(() => {
      const original = caches.delete.bind(caches);
      const log: string[] = [];
      (window as unknown as { __deleted: string[] }).__deleted = log;
      caches.delete = async (name: string) => {
        log.push(name);
        return original(name);
      };
    });
    await page.getByRole("button", { name: "Sign out" }).click();
    await page.waitForURL(/\/admin\/login/);
    expect(
      await page.evaluate(() => (window as unknown as { __deleted: string[] }).__deleted)
    ).toEqual(expect.arrayContaining(cachesBefore));
    expect(await page.evaluate(() => localStorage.getItem("collhive_token"))).toBeNull();
    expect(
      await page.evaluate(() => navigator.serviceWorker.getRegistrations().then((r) => r.length))
    ).toBe(1);
    for (const path of await cachedPaths(page)) {
      expect(path === "/offline.html" || path.startsWith("/_next/static/"), path).toBe(true);
    }
  });
});
