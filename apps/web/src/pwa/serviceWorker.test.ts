/**
 * The service worker (public/sw.js), imported as a module and driven with a fake
 * CacheStorage and fetch: which requests are cached, which go straight to the network,
 * what a failed navigation returns, and what activation deletes. The worker keeps no user
 * data on the device, so every request kind a signed-in session makes is covered here.
 */
import { createRequire } from "node:module";
import { describe, expect, it } from "vitest";

interface Core {
  CACHE_PREFIX: string;
  OFFLINE_URL: string;
  buildIdOf(url: string): string;
  cacheNameFor(buildId: string): string;
  classify(request: unknown, origin: string): "static" | "navigate" | "network";
  precacheOffline(caches: FakeCaches, name: string, base: string): Promise<void>;
  deleteOtherCaches(caches: FakeCaches, name: string): Promise<void>;
  serveStatic(
    request: Request,
    caches: FakeCaches,
    name: string,
    fetchFn: (r: Request) => Promise<Response>,
    waitUntil?: (p: Promise<unknown>) => void
  ): Promise<Response>;
  serveNavigation(
    request: Request,
    caches: FakeCaches,
    name: string,
    fetchFn: (r: Request) => Promise<Response>,
    waitUntil?: (p: Promise<unknown>) => void,
    preload?: Promise<Response | undefined>
  ): Promise<Response>;
  install(scope: unknown): void;
  OPEN_CONVERSATION_MESSAGE: string;
}

const core = createRequire(import.meta.url)("../../public/sw.js") as Core;
const ORIGIN = "https://chat.example.com";

class FakeCache {
  entries = new Map<string, Response>();
  async match(req: Request | string) {
    const hit = this.entries.get(typeof req === "string" ? new URL(req, ORIGIN).href : req.url);
    return hit?.clone();
  }
  async put(req: Request, res: Response) {
    this.entries.set(req.url, res);
  }
  async add(req: Request) {
    this.entries.set(req.url, new Response("offline page"));
  }
}

class FakeCaches {
  stores = new Map<string, FakeCache>();
  async open(name: string) {
    let store = this.stores.get(name);
    if (!store) {
      store = new FakeCache();
      this.stores.set(name, store);
    }
    return store;
  }
  async keys() {
    return [...this.stores.keys()];
  }
  async delete(name: string) {
    return this.stores.delete(name);
  }
  /** Every URL stored in any cache. */
  urls() {
    return [...this.stores.values()].flatMap((s) => [...s.entries.keys()]);
  }
}

function req(
  path: string,
  init: { method?: string; mode?: string; headers?: Record<string, string> } = {}
) {
  const headers = new Headers(init.headers);
  return {
    method: init.method ?? "GET",
    url: `${ORIGIN}${path}`,
    mode: init.mode ?? "no-cors",
    headers,
  };
}

const NAME = core.cacheNameFor("abc123");

describe("classify", () => {
  it.each([
    ["a hashed static asset", req("/_next/static/chunks/app-1a2b.js"), "static"],
    ["a navigation", req("/", { mode: "navigate" }), "navigate"],
    ["an admin page navigation", req("/admin/personas", { mode: "navigate" }), "navigate"],
    ["an API read", req("/api/conversations"), "network"],
    [
      "an API read carrying credentials",
      req("/api/me", { headers: { Authorization: "Bearer x" } }),
      "network",
    ],
    ["an attachment download", req("/api/conversations/1/attachments/2/download"), "network"],
    ["a page's data fetch", req("/some/page"), "network"],
    ["the auth callback", req("/auth/callback?code=1", { mode: "navigate" }), "navigate"],
    [
      "a Range request for a hashed asset",
      req("/_next/static/media/v.mp4", { headers: { Range: "bytes=0-99" } }),
      "network",
    ],
    ["a POST", req("/_next/static/x.js", { method: "POST" }), "network"],
    ["a WebSocket upgrade", req("/ws/chat", { headers: { Upgrade: "websocket" } }), "network"],
    ["the offline page itself", req("/offline.html"), "network"],
  ])("%s", (_label, request, expected) => {
    expect(core.classify(request, ORIGIN)).toBe(expected);
  });

  it("sends a cross-origin request to the network, static path or not", () => {
    const other = { ...req("/x"), url: "https://cdn.example.net/_next/static/a.js" };
    expect(core.classify(other, ORIGIN)).toBe("network");
    const nav = { ...req("/", { mode: "navigate" }), url: "https://idp.example.org/authorize" };
    expect(core.classify(nav, ORIGIN)).toBe("network");
  });
});

describe("static assets", () => {
  it("fetches once, stores the 200, and serves the next request from the cache", async () => {
    const caches = new FakeCaches();
    let fetched = 0;
    const fetchFn = async () => {
      fetched += 1;
      return new Response("chunk", { status: 200 });
    };
    const request = new Request(`${ORIGIN}/_next/static/chunks/a.js`);
    const first = await core.serveStatic(request, caches, NAME, fetchFn);
    expect(await first.text()).toBe("chunk");
    const second = await core.serveStatic(request, caches, NAME, fetchFn);
    expect(await second.text()).toBe("chunk");
    expect(fetched).toBe(1);
    expect(caches.urls()).toEqual([`${ORIGIN}/_next/static/chunks/a.js`]);
  });

  it("hands the response back before the copy is stored, and stores it afterwards", async () => {
    const caches = new FakeCaches();
    const pending: Promise<unknown>[] = [];
    const request = new Request(`${ORIGIN}/_next/static/chunks/slow.js`);
    const res = await core.serveStatic(
      request,
      caches,
      NAME,
      async () => new Response("c"),
      (p) => pending.push(p)
    );
    expect(await res.text()).toBe("c");
    expect(pending).toHaveLength(1);
    await Promise.all(pending);
    expect(caches.urls()).toEqual([`${ORIGIN}/_next/static/chunks/slow.js`]);
  });

  it("does not store a redirected 200", async () => {
    const caches = new FakeCaches();
    const request = new Request(`${ORIGIN}/_next/static/chunks/moved.js`);
    const redirected = new Response("x", { status: 200 });
    Object.defineProperty(redirected, "redirected", { value: true });
    await core.serveStatic(request, caches, NAME, async () => redirected);
    expect(caches.urls()).toEqual([]);
  });

  it("does not store an error response", async () => {
    const caches = new FakeCaches();
    const request = new Request(`${ORIGIN}/_next/static/chunks/gone.js`);
    const res = await core.serveStatic(
      request,
      caches,
      NAME,
      async () => new Response("no", { status: 404 })
    );
    expect(res.status).toBe(404);
    expect(caches.urls()).toEqual([]);
  });
});

describe("navigation", () => {
  const nav = new Request(`${ORIGIN}/`);

  it("returns the network's answer and stores nothing of it", async () => {
    const caches = new FakeCaches();
    await core.precacheOffline(caches, NAME, ORIGIN);
    const res = await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => new Response("<html>user data</html>")
    );
    expect(await res.text()).toBe("<html>user data</html>");
    expect(caches.urls()).toEqual([`${ORIGIN}/offline.html`]);
  });

  it("uses the browser's navigation preload answer instead of asking the network again", async () => {
    const caches = new FakeCaches();
    let asked = 0;
    const res = await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => {
        asked += 1;
        return new Response("network");
      },
      undefined,
      Promise.resolve(new Response("preloaded"))
    );
    expect(await res.text()).toBe("preloaded");
    expect(asked).toBe(0);
  });

  it("asks the network when the preload rejects, and does not show the offline page", async () => {
    const caches = new FakeCaches();
    await core.precacheOffline(caches, NAME, ORIGIN);
    const res = await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => new Response("network"),
      undefined,
      Promise.reject(new TypeError("preload failed"))
    );
    expect(await res.text()).toBe("network");
  });

  it("shows the offline page when the preload rejects and the network fails too", async () => {
    const caches = new FakeCaches();
    await core.precacheOffline(caches, NAME, ORIGIN);
    const res = await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => {
        throw new TypeError("Failed to fetch");
      },
      undefined,
      Promise.reject(new TypeError("preload failed"))
    );
    expect(await res.text()).toBe("offline page");
  });

  it("asks the network when there is no preload answer", async () => {
    const res = await core.serveNavigation(
      nav,
      new FakeCaches(),
      NAME,
      async () => new Response("network"),
      undefined,
      Promise.resolve(undefined)
    );
    expect(await res.text()).toBe("network");
  });

  it("returns an HTTP error from the server as is, not the offline page", async () => {
    const caches = new FakeCaches();
    await core.precacheOffline(caches, NAME, ORIGIN);
    const res = await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => new Response("boom", { status: 500 })
    );
    expect(res.status).toBe(500);
  });

  it("falls back to the offline page when the network fails", async () => {
    const caches = new FakeCaches();
    await core.precacheOffline(caches, NAME, ORIGIN);
    const res = await core.serveNavigation(nav, caches, NAME, async () => {
      throw new TypeError("Failed to fetch");
    });
    expect(await res.text()).toBe("offline page");
  });

  it("puts the offline page back after a sign-out cleared it", async () => {
    const caches = new FakeCaches();
    const waits: Promise<unknown>[] = [];
    await core.serveNavigation(
      nav,
      caches,
      NAME,
      async () => new Response("ok"),
      (p) => waits.push(p)
    );
    await Promise.all(waits);
    expect(caches.urls()).toEqual([`${ORIGIN}/offline.html`]);
  });

  it("answers a plain 503 when the network fails and there is no offline page", async () => {
    const res = await core.serveNavigation(nav, new FakeCaches(), NAME, async () => {
      throw new TypeError("Failed to fetch");
    });
    expect(res.status).toBe(503);
  });
});

describe("activation and updates", () => {
  it("deletes every cache of another name", async () => {
    const caches = new FakeCaches();
    await caches.open(core.cacheNameFor("old"));
    await caches.open("something-else");
    await caches.open(NAME);
    await core.deleteOtherCaches(caches, NAME);
    expect(await caches.keys()).toEqual([NAME]);
  });

  it("reads the build id from the script URL, and names the cache after it", () => {
    expect(core.buildIdOf(`${ORIGIN}/sw.js?v=abc123`)).toBe("abc123");
    expect(core.buildIdOf(`${ORIGIN}/sw.js`)).toBe("dev");
    expect(core.cacheNameFor("abc123")).toBe(`${core.CACHE_PREFIX}abc123`);
  });

  it("precaches the offline page on install, skips waiting, and claims clients on activate", async () => {
    const listeners: Record<string, (e: unknown) => void> = {};
    const caches = new FakeCaches();
    const calls: string[] = [];
    await caches.open("collhive-app-previous");
    core.install({
      location: { href: `${ORIGIN}/sw.js?v=abc123`, origin: ORIGIN },
      caches,
      addEventListener: (type: string, fn: (e: unknown) => void) => {
        listeners[type] = fn;
      },
      skipWaiting: async () => {
        calls.push("skipWaiting");
      },
      clients: {
        claim: async () => {
          calls.push("claim");
        },
      },
      fetch: async () => new Response("x"),
    });
    for (const type of ["install", "activate"]) {
      let work: Promise<unknown> = Promise.resolve();
      listeners[type]({ waitUntil: (p: Promise<unknown>) => (work = p) });
      await work;
    }
    expect(calls).toEqual(["skipWaiting", "claim"]);
    expect(await caches.keys()).toEqual([NAME]);
    expect(caches.urls()).toEqual([`${ORIGIN}/offline.html`]);
  });

  it("does not answer a request it classifies as network only", () => {
    const listeners: Record<string, (e: unknown) => void> = {};
    core.install({
      location: { href: `${ORIGIN}/sw.js?v=abc123`, origin: ORIGIN },
      caches: new FakeCaches(),
      addEventListener: (type: string, fn: (e: unknown) => void) => {
        listeners[type] = fn;
      },
    });
    let answered = false;
    listeners.fetch({ request: req("/api/conversations"), respondWith: () => (answered = true) });
    expect(answered).toBe(false);
  });
});

describe("push notifications", () => {
  const CONVERSATION = "0b0f8e2e-3f55-4c1a-9a53-2f6d5f0e4c11";

  type Listener = (e: unknown) => void;
  function installWorker(clientsApi: unknown) {
    const listeners: Record<string, Listener> = {};
    const shown: { title: string; options: Record<string, unknown> }[] = [];
    core.install({
      location: { href: `${ORIGIN}/sw.js?v=abc123`, origin: ORIGIN },
      caches: new FakeCaches(),
      clients: clientsApi,
      registration: {
        showNotification: async (title: string, options: Record<string, unknown>) => {
          shown.push({ title, options });
        },
      },
      addEventListener: (type: string, fn: Listener) => {
        listeners[type] = fn;
      },
    });
    return { listeners, shown };
  }

  async function push(listeners: Record<string, Listener>, data: unknown) {
    let work: Promise<unknown> = Promise.resolve();
    listeners.push({ data, waitUntil: (p: Promise<unknown>) => (work = p) });
    await work;
  }

  async function click(
    listeners: Record<string, Listener>,
    notificationData: unknown,
    closed: string[] = []
  ) {
    let work: Promise<unknown> = Promise.resolve();
    listeners.notificationclick({
      notification: { data: notificationData, close: () => closed.push("closed") },
      waitUntil: (p: Promise<unknown>) => (work = p),
    });
    await work;
  }

  const payload = {
    title: "Sales: your answer is ready",
    body: "Q3 forecast",
    tag: CONVERSATION,
    data: { url: `/?conversation=${CONVERSATION}` },
  };

  it("shows the notification a push carries, tagged with its conversation", async () => {
    const { listeners, shown } = installWorker({});
    await push(listeners, { json: () => payload });
    expect(shown).toEqual([
      {
        title: "Sales: your answer is ready",
        options: {
          body: "Q3 forecast",
          tag: CONVERSATION,
          renotify: true,
          data: { url: `/?conversation=${CONVERSATION}` },
        },
      },
    ]);
  });

  it("still shows something when the payload is empty or unreadable", async () => {
    const { listeners, shown } = installWorker({});
    await push(listeners, null);
    await push(listeners, {
      json: () => {
        throw new Error("not json");
      },
    });
    expect(shown.map((n) => n.title)).toEqual(["CollHive", "CollHive"]);
    expect(shown[0].options).toMatchObject({ body: "", renotify: false, data: { url: "/" } });
  });

  it("focuses an open window and tells it which conversation to show", async () => {
    const messages: unknown[] = [];
    const win = {
      url: `${ORIGIN}/`,
      focused: false,
      focus: async () => win,
      postMessage: (m: unknown) => messages.push(m),
    };
    const opened: string[] = [];
    const { listeners } = installWorker({
      matchAll: async () => [win],
      openWindow: async (u: string) => opened.push(u),
    });
    const closed: string[] = [];
    await click(listeners, payload.data, closed);
    expect(closed).toEqual(["closed"]);
    expect(messages).toEqual([
      { type: core.OPEN_CONVERSATION_MESSAGE, conversationId: CONVERSATION },
    ]);
    expect(opened).toEqual([]);
  });

  it("opens a window on the conversation when none is open", async () => {
    const opened: string[] = [];
    const { listeners } = installWorker({
      matchAll: async () => [{ url: "https://other.example/", focus: async () => {} }],
      openWindow: async (u: string) => opened.push(u),
    });
    await click(listeners, payload.data);
    expect(opened).toEqual([`${ORIGIN}/?conversation=${CONVERSATION}`]);
  });

  it("never opens an address on another origin", async () => {
    const opened: string[] = [];
    const { listeners } = installWorker({
      matchAll: async () => [],
      openWindow: async (u: string) => opened.push(u),
    });
    await click(listeners, { url: "https://evil.example/phish" });
    expect(opened).toEqual([`${ORIGIN}/`]);
  });
});
