/**
 * This browser's Web Push subscription: when it can work (no Push API; an iPhone or iPad where
 * the app is not on the Home Screen), what it registers, and that the device id is the SHA-256 of
 * the endpoint (the server derives the same). The browser's pieces are replaced by fakes through
 * the `PushEnv` seam; the hash is the real WebCrypto.
 */
import { createHash, webcrypto } from "node:crypto";
import { describe, expect, it, vi } from "vitest";
import { createWebPushDevice, deviceLabel, endpointHash, type PushEnv } from "./webPush";

const ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc";
const IPHONE =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1";
const ANDROID =
  "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36";

function bytes(...values: number[]): ArrayBuffer {
  return new Uint8Array(values).buffer;
}

function fakeSubscription(endpoint = ENDPOINT, key = new Uint8Array([1, 2, 3])) {
  return {
    endpoint,
    options: { applicationServerKey: key.buffer },
    getKey: (name: string) => (name === "p256dh" ? bytes(251, 255) : bytes(250)),
    unsubscribe: vi.fn(async () => true),
  };
}

function env(over: {
  userAgent?: string;
  standalone?: boolean;
  displayStandalone?: boolean;
  push?: boolean;
  permission?: NotificationPermission;
  subscription?: ReturnType<typeof fakeSubscription> | null;
  subscribed?: ReturnType<typeof fakeSubscription>;
  worker?: boolean;
}) {
  let current = over.subscription ?? null;
  const pushManager = {
    getSubscription: vi.fn(async () => current),
    subscribe: vi.fn(async () => {
      current = over.subscribed ?? fakeSubscription();
      return current;
    }),
  };
  const navigator = {
    userAgent: over.userAgent ?? ANDROID,
    platform: "Linux armv8l",
    maxTouchPoints: 5,
    standalone: over.standalone,
    ...(over.worker === false
      ? {}
      : {
          serviceWorker: {
            ready: Promise.resolve({ pushManager }),
            getRegistration: async () => ({ pushManager }),
          },
        }),
  } as unknown as PushEnv["navigator"];
  const value: PushEnv = {
    navigator,
    matchMedia: () => ({ matches: over.displayStandalone === true }),
    hasPushManager: over.push !== false,
    notification: {
      permission: over.permission ?? "default",
      requestPermission: async () => "granted",
    },
    crypto: webcrypto as unknown as Crypto,
  };
  return { value, pushManager };
}

describe("support", () => {
  it("is supported with the Push API and a service worker", () => {
    expect(createWebPushDevice(() => env({}).value).support()).toBe("supported");
  });

  it("is unsupported without PushManager, Notification or a service worker", () => {
    expect(createWebPushDevice(() => env({ push: false }).value).support()).toBe("unsupported");
    expect(createWebPushDevice(() => env({ worker: false }).value).support()).toBe("unsupported");
    const noNotification = env({}).value;
    noNotification.notification = undefined;
    expect(createWebPushDevice(() => noNotification).support()).toBe("unsupported");
  });

  it("needs the Home Screen on an iPhone that has not installed the app", () => {
    const device = createWebPushDevice(() => env({ userAgent: IPHONE, push: false }).value);
    expect(device.support()).toBe("needs_install");
  });

  it("works on an iPhone once the app is installed, by either signal", () => {
    expect(
      createWebPushDevice(() => env({ userAgent: IPHONE, standalone: true }).value).support()
    ).toBe("supported");
    expect(
      createWebPushDevice(() => env({ userAgent: IPHONE, displayStandalone: true }).value).support()
    ).toBe("supported");
  });
});

describe("the device id", () => {
  it("is the SHA-256 of the endpoint in hex, like the server's", async () => {
    expect(await endpointHash(ENDPOINT, webcrypto as unknown as Crypto)).toBe(
      createHash("sha256").update(ENDPOINT).digest("hex")
    );
  });

  it("is that of this browser's subscription, or null without one", async () => {
    const withSub = createWebPushDevice(() => env({ subscription: fakeSubscription() }).value);
    expect(await withSub.deviceId()).toBe(createHash("sha256").update(ENDPOINT).digest("hex"));
    expect(await createWebPushDevice(() => env({}).value).deviceId()).toBeNull();
  });
});

describe("subscribe", () => {
  // base64url of bytes [1, 2, 3]
  const KEY = "AQID";

  it("subscribes with the install's key and returns the flattened subscription and a label", async () => {
    const { value, pushManager } = env({});
    const data = await createWebPushDevice(() => value).subscribe(KEY);
    expect(pushManager.subscribe).toHaveBeenCalledWith({
      userVisibleOnly: true,
      applicationServerKey: new Uint8Array([1, 2, 3]),
    });
    expect(data).toEqual({
      endpoint: ENDPOINT,
      p256dh: "-_8",
      auth: "-g",
      label: "Chrome on Android",
    });
  });

  it("reuses a subscription made for the same key", async () => {
    const { value, pushManager } = env({ subscription: fakeSubscription() });
    await createWebPushDevice(() => value).subscribe(KEY);
    expect(pushManager.subscribe).not.toHaveBeenCalled();
  });

  it("replaces a subscription made for another key", async () => {
    const stale = fakeSubscription(ENDPOINT, new Uint8Array([9, 9]));
    const { value, pushManager } = env({ subscription: stale });
    await createWebPushDevice(() => value).subscribe(KEY);
    expect(stale.unsubscribe).toHaveBeenCalledOnce();
    expect(pushManager.subscribe).toHaveBeenCalledOnce();
  });
});

describe("unsubscribe", () => {
  it("drops the browser's subscription", async () => {
    const sub = fakeSubscription();
    await createWebPushDevice(() => env({ subscription: sub }).value).unsubscribe();
    expect(sub.unsubscribe).toHaveBeenCalledOnce();
  });

  it("is a no-op without one", async () => {
    await expect(createWebPushDevice(() => env({}).value).unsubscribe()).resolves.toBeUndefined();
  });
});

describe("permission", () => {
  it("reads the browser's, and asks through it", async () => {
    const device = createWebPushDevice(() => env({ permission: "denied" }).value);
    expect(device.permission()).toBe("denied");
    expect(await device.requestPermission()).toBe("granted");
  });
});

describe("deviceLabel", () => {
  it("names the browser and the system, never the full user agent", () => {
    expect(deviceLabel(IPHONE)).toBe("Safari on iPhone");
    expect(deviceLabel(ANDROID)).toBe("Chrome on Android");
    expect(
      deviceLabel("Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0")
    ).toBe("Firefox on Linux");
    expect(deviceLabel("curl/8")).toBe("Browser");
  });
});
