import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import {
  MOCK_MODEL_DISPLAY_NAME,
  MOCK_PROVIDER_NAME,
  pointModelAtMockLlm,
} from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin } from "./fixtures/login";
import { selectPersona } from "./fixtures/personaPicker";
import { seedChatSkillForDevAdmin } from "./fixtures/seedChatSkill";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The chat as an installable app, in the production build `make e2e` runs: the manifest and
 * install files are public and well formed, the service worker registers and controls the
 * page, it caches only hashed static assets and the offline page (never an API response or
 * a page), a failed navigation shows the offline page, and signing out deletes its caches.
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

async function waitForControl(page: Page): Promise<void> {
  await page.evaluate(() => navigator.serviceWorker.ready.then(() => undefined));
  await page.reload();
  await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
}

test.describe("install files are public and valid", () => {
  test("the manifest, worker, offline page and icons are served without a session", async ({
    request,
  }) => {
    const manifestResponse = await request.get("/manifest.webmanifest", { maxRedirects: 0 });
    expect(manifestResponse.status()).toBe(200);
    const manifest = await manifestResponse.json();
    expect(manifest).toMatchObject({
      name: "CollHive",
      short_name: "CollHive",
      start_url: "/",
      scope: "/",
      display: "standalone",
    });
    expect(manifest.icons.length).toBeGreaterThanOrEqual(3);

    const worker = await request.get("/sw.js?v=e2e", { maxRedirects: 0 });
    expect(worker.status()).toBe(200);
    expect(worker.headers()["cache-control"]).toContain("no-cache");
    expect(worker.headers()["content-type"]).toContain("javascript");

    const offline = await request.get("/offline.html", { maxRedirects: 0 });
    expect(offline.status()).toBe(200);
    expect(await offline.text()).toContain("CollHive is offline");

    for (const icon of manifest.icons as { src: string; type: string }[]) {
      const res = await request.get(icon.src, { maxRedirects: 0 });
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
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: Awaited<ReturnType<typeof seedChatSkillForDevAdmin>> | undefined;
    const replyText = `E2E installable reply ${Date.now()}`;

    try {
      const providers = await client.admin.listProviders();
      const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
      if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
      const models = await client.admin.listModels(provider.id);
      const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
      if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);

      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedChatSkillForDevAdmin(client, mockModel.id);
      mockLlm.script([{ type: "text", content: replyText }]);

      // The worker registers and, after a reload, controls the page.
      await waitForControl(page);

      // Open a conversation and send a message: API calls, a WebSocket and page loads.
      await page.goto("/");
      await selectPersona(page, seeded.personaName);
      const composer = page.getByPlaceholder("Message…");
      await composer.waitFor();
      await sendMessage(page, composer, "Hello from the installed app.");
      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      // Only hashed static assets and the offline page are on the device.
      const paths = await cachedPaths(page);
      expect(paths).toContain("/offline.html");
      expect(paths.some((p) => p.startsWith("/_next/static/"))).toBe(true);
      for (const path of paths) {
        expect(path === "/offline.html" || path.startsWith("/_next/static/"), path).toBe(true);
      }
      expect(paths.some((p) => p.startsWith("/api/"))).toBe(false);

      // Offline: a navigation shows the offline page, not the browser's error page.
      await context.setOffline(true);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.getByRole("heading", { name: "CollHive is offline" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
      await context.setOffline(false);

      // Sign out: the worker's caches are deleted (and the session ends).
      await page.goto("/");
      await composer.waitFor();
      await page.evaluate(() => {
        const original = caches.delete.bind(caches);
        const log: string[] = [];
        (window as unknown as { __deleted: string[] }).__deleted = log;
        caches.delete = async (name: string) => {
          log.push(name);
          return original(name);
        };
      });
      const cachesBefore = await page.evaluate(() => caches.keys());
      expect(cachesBefore.length).toBeGreaterThan(0);
      await page.getByRole("button", { name: "Dev Admin" }).click();
      const deleted = page.evaluate(
        () =>
          new Promise<string[]>((resolve) => {
            const w = window as unknown as { __deleted: string[] };
            const t = setInterval(() => {
              if (w.__deleted.length > 0) {
                clearInterval(t);
                resolve(w.__deleted);
              }
            }, 20);
          })
      );
      await page
        .getByRole("menu", { name: "Settings" })
        .getByRole("menuitem", { name: "Sign out" })
        .click();
      expect(await deleted).toEqual(cachesBefore);
      await page.waitForURL(/\/signed-out/);

      // The worker stays registered; what its caches hold again is still only static assets.
      expect(
        await page.evaluate(() => navigator.serviceWorker.getRegistrations().then((r) => r.length))
      ).toBe(1);
      for (const path of await cachedPaths(page)) {
        expect(path === "/offline.html" || path.startsWith("/_next/static/"), path).toBe(true);
      }
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
