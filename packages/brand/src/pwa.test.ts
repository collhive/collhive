/**
 * What the two installable apps share: both manifests, the viewport and Apple tags, when
 * the worker registers, and the sign-out cache clear. Also pins the files those point at:
 * the icons exist at their declared sizes and differ between the apps, the offline pages
 * use the brand tokens' own colours, and both apps ship the same worker.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { colors, lightColors } from "./colors";
import {
  appHeadMetadata,
  appManifest,
  appViewport,
  clearAppCaches,
  serviceWorkerUrl,
  shouldRegisterServiceWorker,
} from "./pwa";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const read = (...parts: string[]) => readFileSync(join(ROOT, ...parts));
/** A PNG's width and height from its IHDR chunk. */
function pngSize(file: Buffer): [number, number] {
  return [file.readUInt32BE(16), file.readUInt32BE(20)];
}

describe("manifests", () => {
  it("the chat opens at / as CollHive", () => {
    const m = appManifest("chat");
    expect(m).toMatchObject({
      name: "CollHive",
      short_name: "CollHive",
      start_url: "/",
      id: "/",
      scope: "/",
      display: "standalone",
    });
  });

  it("Studio opens at /admin as CollHive Studio, with the scope still /", () => {
    const m = appManifest("studio");
    expect(m).toMatchObject({
      name: "CollHive Studio",
      short_name: "Studio",
      start_url: "/admin",
      id: "/admin",
      // /auth/callback, the sign-in return, is outside /admin and must stay in the app.
      scope: "/",
      display: "standalone",
    });
  });

  it.each(["chat", "studio"] as const)("%s takes its colours from the brand tokens", (app) => {
    const m = appManifest(app);
    expect(m.theme_color).toBe(colors.ink);
    expect(m.background_color).toBe(colors.ink);
  });

  it.each(["chat", "studio"] as const)("%s declares the any and maskable icons", (app) => {
    const icons = appManifest(app).icons;
    expect(icons.map((i) => [i.src, i.sizes, i.purpose])).toEqual([
      ["/icons/icon-192.png", "192x192", "any"],
      ["/icons/icon-512.png", "512x512", "any"],
      ["/icons/icon-maskable-512.png", "512x512", "maskable"],
    ]);
  });
});

describe("viewport and head metadata", () => {
  it("covers the notch and sets the browser bar colour per theme from the tokens", () => {
    const v = appViewport();
    expect(v.viewportFit).toBe("cover");
    expect(v.themeColor).toEqual([
      { media: "(prefers-color-scheme: light)", color: lightColors.ink },
      { media: "(prefers-color-scheme: dark)", color: colors.ink },
    ]);
  });

  it("names the home-screen app and uses the default status bar", () => {
    expect(appHeadMetadata("chat").appleWebApp).toEqual({
      capable: true,
      title: "CollHive",
      statusBarStyle: "default",
    });
    expect(appHeadMetadata("studio").appleWebApp.title).toBe("Studio");
    expect(appHeadMetadata("chat").other["apple-mobile-web-app-capable"]).toBe("yes");
    expect(appHeadMetadata("chat").icons.apple[0].url).toBe("/icons/apple-touch-icon.png");
  });
});

describe("shouldRegisterServiceWorker", () => {
  const prod = { production: true };
  it.each([
    ["https", { ...prod, protocol: "https:", hostname: "chat.example.com" }, true],
    ["http on localhost", { ...prod, protocol: "http:", hostname: "localhost" }, true],
    ["http on 127.0.0.1", { ...prod, protocol: "http:", hostname: "127.0.0.1" }, true],
    ["http on another host", { ...prod, protocol: "http:", hostname: "chat.example.com" }, false],
    [
      "a development build on https",
      { production: false, protocol: "https:", hostname: "a.example" },
      false,
    ],
    [
      "a development build on localhost",
      { production: false, protocol: "http:", hostname: "localhost" },
      false,
    ],
  ])("%s", (_label, env, expected) => {
    expect(shouldRegisterServiceWorker(env)).toBe(expected);
  });

  it.each([
    ["/login", false],
    ["/login/", false],
    ["/setup/abc-123", false],
    ["/signed-out", false],
    ["/", true],
    ["/loginx", true],
  ])("with sign-in prefixes, %s registers: %s", (pathname, expected) => {
    expect(
      shouldRegisterServiceWorker({
        production: true,
        protocol: "https:",
        hostname: "chat.example.com",
        pathname,
        skipPathPrefixes: ["/login", "/setup", "/signed-out"],
      })
    ).toBe(expected);
  });

  it("puts the build id on the script URL", () => {
    expect(serviceWorkerUrl("a1b2")).toBe("/sw.js?v=a1b2");
  });
});

describe("clearAppCaches", () => {
  it("deletes every cache and nothing else", async () => {
    const names = new Set(["collhive-app-1", "collhive-app-2", "other"]);
    await clearAppCaches({
      keys: async () => [...names],
      delete: async (n: string) => names.delete(n),
    });
    expect(names.size).toBe(0);
  });

  it("does nothing, and does not throw, without CacheStorage or when it fails", async () => {
    await expect(clearAppCaches(undefined)).resolves.toBeUndefined();
    await expect(
      clearAppCaches({
        keys: async () => {
          throw new Error("blocked");
        },
        delete: async () => false,
      })
    ).resolves.toBeUndefined();
  });
});

describe("the files the metadata points at", () => {
  const SIZES: Record<string, [number, number]> = {
    "icon-192.png": [192, 192],
    "icon-512.png": [512, 512],
    "icon-maskable-512.png": [512, 512],
    "apple-touch-icon.png": [180, 180],
    "favicon-32.png": [32, 32],
  };

  it.each(["web", "admin"])("%s has every icon at its declared size", (app) => {
    for (const [file, size] of Object.entries(SIZES)) {
      expect(pngSize(read("apps", app, "public", "icons", file)), file).toEqual(size);
    }
  });

  it("Studio's icons differ from the chat's", () => {
    for (const file of Object.keys(SIZES)) {
      expect(
        read("apps", "web", "public", "icons", file).equals(
          read("apps", "admin", "public", "icons", file)
        )
      ).toBe(false);
    }
  });

  it("both apps ship the same service worker", () => {
    expect(
      read("apps", "admin", "public", "sw.js").equals(read("apps", "web", "public", "sw.js"))
    ).toBe(true);
  });

  it.each([
    ["web", "CollHive"],
    ["admin", "CollHive Studio"],
  ])("%s's offline page names the app and uses only brand colours", (app, name) => {
    const html = read("apps", app, "public", "offline.html").toString("utf-8");
    expect(html).toContain(`<title>${name} is offline</title>`);
    expect(html).toContain('id="retry"');
    // Nothing is loaded: no script or stylesheet src, no image, no fetch.
    expect(html).not.toMatch(/<(script|link|img)[^>]+(src|href)=/);
    expect(html).not.toContain("fetch(");
    const tokens = readFileSync(
      join(ROOT, "packages", "brand", "src", "tokens.css"),
      "utf-8"
    ).toLowerCase();
    const hexes = new Set(html.toLowerCase().match(/#[0-9a-f]{6}\b/g));
    expect(hexes.size).toBeGreaterThan(0);
    for (const hex of hexes) expect(tokens, hex).toContain(hex);
  });
});
