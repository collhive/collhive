/*
 * CollHive service worker (hand-written; no workbox, no next-pwa).
 *
 * It exists to make the app installable and to show an offline page. It keeps
 * NO user data on the device: conversations are encrypted per user on the
 * server, and a copy here would undo that. The rules, in one place:
 *
 *   - Same-origin GETs to /_next/static/ (content-hashed, so a URL never changes
 *     its bytes) are cached, cache-first.
 *   - /offline.html is precached on install and served when a navigation fails
 *     because the network is down.
 *   - Everything else goes straight to the network and is never stored: /api/*,
 *     WebSockets, page HTML, /auth/*, any request with an Authorization header,
 *     anything cross-origin, and attachment downloads.
 *   - Web Push: a `push` event shows the notification the server sent (a title, a
 *     body, a tag and the conversation's address: names and titles only, never message
 *     content); tapping it focuses an open chat and tells it which conversation to show,
 *     or opens one. Nothing from a push is stored.
 *   - The cache name carries the build id (the `?v=` the page registers this
 *     script with), so a new release's worker deletes every other cache on
 *     activate and takes over at once.
 *
 * The logic is a plain object so a vitest can `require` this file without a
 * browser (the module branch at the bottom); in a worker it installs itself.
 * apps/web/public/sw.js and apps/admin/public/sw.js are the same file; a test
 * fails when they differ.
 */
((root, factory) => {
  const core = factory();
  if (typeof module === "object" && module && module.exports) {
    module.exports = core;
  } else {
    core.install(root);
  }
})(typeof self !== "undefined" ? self : this, () => {
  const CACHE_PREFIX = "collhive-app-";
  const OFFLINE_URL = "/offline.html";
  const STATIC_PREFIX = "/_next/static/";

  /** The build id a script URL carries as `?v=`; "dev" when it has none. */
  function buildIdOf(scriptUrl) {
    try {
      return new URL(scriptUrl).searchParams.get("v") || "dev";
    } catch {
      return "dev";
    }
  }

  function cacheNameFor(buildId) {
    return CACHE_PREFIX + buildId;
  }

  /**
   * How a request is handled: "static" (cache-first), "navigate" (network, the
   * offline page when the network is down) or "network" (never touched).
   * `request` needs method, url, mode and headers.get.
   */
  function classify(request, origin) {
    if (request.method !== "GET") return "network";
    let url;
    try {
      url = new URL(request.url);
    } catch {
      return "network";
    }
    if (url.origin !== origin) return "network";
    if (request.headers.get("Authorization")) return "network";
    // A partial-content request is answered by the network, never from a stored whole file.
    if (request.headers.get("Range")) return "network";
    const upgrade = request.headers.get("Upgrade");
    if (upgrade && upgrade.toLowerCase() === "websocket") return "network";
    if (url.pathname.indexOf(STATIC_PREFIX) === 0) return "static";
    if (request.mode === "navigate") return "navigate";
    return "network";
  }

  /** True for a response worth keeping: a complete 200 that is not opaque (a cross-origin, unreadable one). */
  function cacheable(response) {
    return (
      !!response &&
      response.status === 200 &&
      !response.redirected &&
      response.type !== "opaque" &&
      response.type !== "opaqueredirect" &&
      response.type !== "error"
    );
  }

  /** The offline page's request, always revalidated (`base` is any URL on the app's origin). */
  function offlineRequest(base) {
    return new Request(new URL(OFFLINE_URL, base).href, { cache: "reload" });
  }

  /** Puts the offline page back if a sign-out cleared it. */
  async function ensureOfflinePage(caches, cacheName, base) {
    const cache = await caches.open(cacheName);
    if (await cache.match(OFFLINE_URL)) return;
    await cache.add(offlineRequest(base));
  }

  async function precacheOffline(caches, cacheName, base) {
    const cache = await caches.open(cacheName);
    await cache.add(offlineRequest(base));
  }

  /** Deletes every cache that is not `cacheName`. */
  async function deleteOtherCaches(caches, cacheName) {
    const names = await caches.keys();
    await Promise.all(
      names.filter((name) => name !== cacheName).map((name) => caches.delete(name))
    );
  }

  /**
   * Cache-first for a hashed static asset. The response goes back to the page at once; storing
   * its copy happens afterwards (`waitUntil`), so a first visit is not slower than no worker.
   */
  async function serveStatic(request, caches, cacheName, fetchFn, waitUntil) {
    const cache = await caches.open(cacheName);
    const hit = await cache.match(request);
    if (hit) return hit;
    const response = await fetchFn(request);
    if (cacheable(response)) {
      const store = cache.put(request, response.clone()).catch(() => {
        /* a full or blocked cache only means this asset is fetched again next time */
      });
      if (waitUntil) waitUntil(store);
      else await store;
    }
    return response;
  }

  /** The network; the offline page only when the network itself failed. */
  async function serveNavigation(request, caches, cacheName, fetchFn, waitUntil, preload) {
    try {
      // The browser may have started the request while the worker was starting (navigation
      // preload); use that answer rather than asking again.
      // A preload that rejects is not a network failure: fall through to asking the network.
      const preloaded = preload ? await Promise.resolve(preload).catch(() => undefined) : undefined;
      const response = preloaded || (await fetchFn(request));
      if (waitUntil) {
        waitUntil(
          ensureOfflinePage(caches, cacheName, request.url).catch(() => {
            /* offline page is best effort here */
          })
        );
      }
      return response;
    } catch {
      const cache = await caches.open(cacheName);
      const offline = await cache.match(OFFLINE_URL);
      if (offline) return offline;
      return new Response("You are offline.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      });
    }
  }

  const OPEN_CONVERSATION_MESSAGE = "collhive:open-conversation";
  const FALLBACK_TITLE = "CollHive";

  /** What a push payload shows; an unreadable one still shows something, as a browser requires. */
  function parsePush(data) {
    let payload = null;
    try {
      payload = data ? data.json() : null;
    } catch {
      payload = null;
    }
    if (!payload || typeof payload !== "object") payload = {};
    const target = payload.data && typeof payload.data.url === "string" ? payload.data.url : "/";
    return {
      title: typeof payload.title === "string" && payload.title ? payload.title : FALLBACK_TITLE,
      options: {
        body: typeof payload.body === "string" ? payload.body : "",
        tag: typeof payload.tag === "string" && payload.tag ? payload.tag : undefined,
        // The same tag replaces the earlier notification of a conversation, so a repeat re-alerts.
        renotify: typeof payload.tag === "string" && !!payload.tag,
        data: { url: target },
      },
    };
  }

  /** The address a tapped notification opens: same-origin paths only, else the app's root. */
  function targetOf(notificationData, origin) {
    const raw = notificationData?.url;
    try {
      const url = new URL(typeof raw === "string" ? raw : "/", origin);
      return url.origin === origin ? url.href : new URL("/", origin).href;
    } catch {
      return new URL("/", origin).href;
    }
  }

  /** The conversation a target address names (`?conversation=<id>`), or null. */
  function conversationOf(href) {
    try {
      return new URL(href).searchParams.get("conversation");
    } catch {
      return null;
    }
  }

  /**
   * A tapped notification: an open window of the app is focused and told which conversation to
   * show; with none open, a window is opened on the conversation's address.
   */
  async function openFromNotification(clientsApi, notificationData, origin) {
    const href = targetOf(notificationData, origin);
    const windows = await clientsApi.matchAll({ type: "window", includeUncontrolled: true });
    const mine = windows.filter((w) => {
      try {
        return new URL(w.url).origin === origin;
      } catch {
        return false;
      }
    });
    const open = mine.find((w) => w.focused) || mine[0];
    if (open) {
      const focused = open.focus ? await open.focus() : open;
      const conversationId = conversationOf(href);
      if (conversationId) {
        (focused || open).postMessage({ type: OPEN_CONVERSATION_MESSAGE, conversationId });
      }
      return;
    }
    await clientsApi.openWindow(href);
  }

  function install(scope) {
    const cacheName = cacheNameFor(buildIdOf(scope.location.href));

    scope.addEventListener("install", (event) => {
      event.waitUntil(
        precacheOffline(scope.caches, cacheName, scope.location.origin).then(() =>
          scope.skipWaiting()
        )
      );
    });

    scope.addEventListener("activate", (event) => {
      event.waitUntil(
        deleteOtherCaches(scope.caches, cacheName)
          .then(() => {
            // Starts the page request in parallel with the worker's own start-up.
            const preload = scope.registration?.navigationPreload;
            return preload ? preload.enable().catch(() => {}) : undefined;
          })
          .then(() => scope.clients.claim())
      );
    });

    scope.addEventListener("push", (event) => {
      const shown = parsePush(event.data);
      event.waitUntil(scope.registration.showNotification(shown.title, shown.options));
    });

    scope.addEventListener("notificationclick", (event) => {
      event.notification.close();
      event.waitUntil(
        openFromNotification(scope.clients, event.notification.data, scope.location.origin)
      );
    });

    scope.addEventListener("fetch", (event) => {
      const kind = classify(event.request, scope.location.origin);
      // "network": no respondWith, so the browser fetches it and nothing is stored.
      if (kind === "static") {
        event.respondWith(
          serveStatic(
            event.request,
            scope.caches,
            cacheName,
            (r) => scope.fetch(r),
            (p) => event.waitUntil(p)
          )
        );
      } else if (kind === "navigate") {
        event.respondWith(
          serveNavigation(
            event.request,
            scope.caches,
            cacheName,
            (r) => scope.fetch(r),
            (p) => event.waitUntil(p),
            event.preloadResponse
          )
        );
      }
    });
  }

  return {
    CACHE_PREFIX: CACHE_PREFIX,
    OFFLINE_URL: OFFLINE_URL,
    STATIC_PREFIX: STATIC_PREFIX,
    buildIdOf: buildIdOf,
    cacheNameFor: cacheNameFor,
    classify: classify,
    cacheable: cacheable,
    precacheOffline: precacheOffline,
    deleteOtherCaches: deleteOtherCaches,
    serveStatic: serveStatic,
    serveNavigation: serveNavigation,
    parsePush: parsePush,
    targetOf: targetOf,
    openFromNotification: openFromNotification,
    OPEN_CONVERSATION_MESSAGE: OPEN_CONVERSATION_MESSAGE,
    install: install,
  };
});
