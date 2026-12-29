/**
 * What the two installable web apps (the employee chat and Studio) share: the
 * web app manifest, the viewport and Apple home-screen metadata, the rule for
 * when the service worker registers, and clearing what it cached. Plain objects
 * with no Next or React import, so each app's `app/manifest.ts` and root layout
 * stay a few lines and one vitest pins both.
 *
 * Colours come from `colors.ts` (never typed here), which tokens.css pins. A
 * manifest holds one theme colour and one background, so both use the dark
 * ground the apps open on; the light and dark `themeColor` pair is on the
 * viewport, where a media query can pick.
 */

import { colors, lightColors } from "./colors";

export type InstallableApp = "chat" | "studio";

interface AppIdentity {
  name: string;
  shortName: string;
  description: string;
  /** Where the installed app opens; also its manifest `id`. */
  startUrl: string;
}

const APPS: Record<InstallableApp, AppIdentity> = {
  chat: {
    name: "CollHive",
    shortName: "CollHive",
    description: "CollHive: chat with your organisation's AI assistants",
    startUrl: "/",
  },
  studio: {
    name: "CollHive Studio",
    shortName: "Studio",
    description: "CollHive Studio: set up and run the CollHive AI platform",
    startUrl: "/admin",
  },
};

/** The service worker script; the page registers it with the build id as `?v=`. */
export const SERVICE_WORKER_PATH = "/sw.js";
/** The static page a failed navigation falls back to; precached by the worker. */
export const OFFLINE_PAGE_PATH = "/offline.html";
/** Where each app's generated icons are served from. */
export const APP_ICON_DIR = "/icons";

export interface AppManifest {
  id: string;
  name: string;
  short_name: string;
  description: string;
  start_url: string;
  scope: string;
  display: "standalone";
  theme_color: string;
  background_color: string;
  icons: Array<{ src: string; sizes: string; type: string; purpose: "any" | "maskable" }>;
}

/**
 * The manifest. `scope` is "/" for both apps: Studio starts at /admin, but its
 * sign-in returns to /auth/callback, which is outside /admin, and a narrower
 * scope would send that return out of the installed app.
 */
export function appManifest(app: InstallableApp): AppManifest {
  const { name, shortName, description, startUrl } = APPS[app];
  const icon = (file: string, purpose: "any" | "maskable") => ({
    src: `${APP_ICON_DIR}/${file}`,
    sizes: "512x512",
    type: "image/png",
    purpose,
  });
  return {
    id: startUrl,
    name,
    short_name: shortName,
    description,
    start_url: startUrl,
    scope: "/",
    display: "standalone",
    theme_color: colors.ink,
    background_color: colors.ink,
    icons: [
      { ...icon("icon-192.png", "any"), sizes: "192x192" },
      icon("icon-512.png", "any"),
      icon("icon-maskable-512.png", "maskable"),
    ],
  };
}

/** The `viewport` export: edge to edge (`viewport-fit=cover`) and the browser bar's colour per theme. */
export function appViewport() {
  return {
    width: "device-width",
    initialScale: 1,
    viewportFit: "cover" as const,
    themeColor: [
      { media: "(prefers-color-scheme: light)", color: lightColors.ink },
      { media: "(prefers-color-scheme: dark)", color: colors.ink },
    ],
  };
}

/** The icons and Apple home-screen tags of the root layout's `metadata` export. */
export function appHeadMetadata(app: InstallableApp) {
  const { shortName } = APPS[app];
  return {
    icons: {
      icon: [
        { url: `${APP_ICON_DIR}/favicon-32.png`, sizes: "32x32", type: "image/png" },
        { url: `${APP_ICON_DIR}/icon-192.png`, sizes: "192x192", type: "image/png" },
      ],
      apple: [{ url: `${APP_ICON_DIR}/apple-touch-icon.png`, sizes: "180x180" }],
    },
    appleWebApp: { capable: true, title: shortName, statusBarStyle: "default" as const },
    // Next 16 writes `mobile-web-app-capable` for `capable`; Safari still reads the Apple tag.
    other: { "apple-mobile-web-app-capable": "yes" },
  };
}

/** The worker's script URL for one build: a new build id is a new URL, so the browser updates the worker. */
export function serviceWorkerUrl(buildId: string): string {
  return `${SERVICE_WORKER_PATH}?v=${encodeURIComponent(buildId)}`;
}

/**
 * Whether the page registers the worker: only in a production build, and only
 * where the browser allows one, https or localhost (and not an insecure http host).
 */
export function shouldRegisterServiceWorker(env: {
  production: boolean;
  protocol: string;
  hostname: string;
  /** The page's path, and the path prefixes where the worker is not registered (see below). */
  pathname?: string;
  skipPathPrefixes?: readonly string[];
}): boolean {
  if (!env.production) return false;
  // A page that exists to sign someone in is a fresh visit by someone with no worker yet: the
  // worker is installed on the page they land on after signing in, so it never slows the form.
  const path = env.pathname ?? "";
  if (env.skipPathPrefixes?.some((p) => path === p || path.startsWith(`${p}/`))) return false;
  if (env.protocol === "https:") return true;
  return (
    env.protocol === "http:" &&
    (env.hostname === "localhost" || env.hostname === "127.0.0.1" || env.hostname === "[::1]")
  );
}

/** Deletes every cache the worker made (sign-out). The worker stays registered. */
export async function clearAppCaches(
  storage: Pick<CacheStorage, "keys" | "delete"> | undefined = typeof caches === "undefined"
    ? undefined
    : caches
): Promise<void> {
  if (!storage) return;
  try {
    const names = await storage.keys();
    await Promise.all(names.map((name) => storage.delete(name)));
  } catch {
    // Best effort: sign-out never waits on, or fails for, the cache.
  }
}
