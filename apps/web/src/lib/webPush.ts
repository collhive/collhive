import type { PushDevice, PushSubscriptionData, PushSupport } from "@collhive/chat-core";

/** The browser pieces Web Push uses, so a test can stand in for them. */
export interface PushEnv {
  navigator: Navigator & { standalone?: boolean };
  matchMedia: (query: string) => { matches: boolean };
  hasPushManager: boolean;
  notification:
    | { permission: NotificationPermission; requestPermission(): Promise<NotificationPermission> }
    | undefined;
  crypto: Crypto;
}

/** How long to wait for the service worker before giving up on a subscribe. */
const WORKER_WAIT_MS = 8000;

function browserEnv(): PushEnv {
  return {
    navigator: window.navigator as PushEnv["navigator"],
    matchMedia: (query) => window.matchMedia(query),
    hasPushManager: "PushManager" in window,
    notification: "Notification" in window ? window.Notification : undefined,
    crypto: window.crypto,
  };
}

function isIos(nav: Navigator): boolean {
  return (
    /iPad|iPhone|iPod/.test(nav.userAgent) ||
    // iPadOS reports itself as a Mac with a touch screen.
    (nav.platform === "MacIntel" && nav.maxTouchPoints > 1)
  );
}

function isInstalled(env: PushEnv): boolean {
  return env.navigator.standalone === true || env.matchMedia("(display-mode: standalone)").matches;
}

/** A readable label for a device, taken once from the browser ("Safari on iPhone"). */
export function deviceLabel(userAgent: string): string {
  const browser = /Edg\//.test(userAgent)
    ? "Edge"
    : /OPR\/|Opera/.test(userAgent)
      ? "Opera"
      : /Firefox\/|FxiOS/.test(userAgent)
        ? "Firefox"
        : /Chrome\/|CriOS/.test(userAgent)
          ? "Chrome"
          : /Safari\//.test(userAgent)
            ? "Safari"
            : "Browser";
  const system = /iPhone/.test(userAgent)
    ? "iPhone"
    : /iPad/.test(userAgent)
      ? "iPad"
      : /Android/.test(userAgent)
        ? "Android"
        : /Windows/.test(userAgent)
          ? "Windows"
          : /Mac OS X|Macintosh/.test(userAgent)
            ? "Mac"
            : /Linux|X11/.test(userAgent)
              ? "Linux"
              : null;
  return system ? `${browser} on ${system}` : browser;
}

function base64UrlEncode(bytes: ArrayBuffer | null): string {
  if (!bytes) return "";
  let binary = "";
  for (const byte of new Uint8Array(bytes)) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64UrlDecode(text: string): Uint8Array<ArrayBuffer> {
  const padded =
    text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4);
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
  return out;
}

/** The device's id: the SHA-256 of its push endpoint, hex. The server derives the same. */
export async function endpointHash(endpoint: string, crypto: Crypto): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

function sameKey(a: ArrayBuffer | null | undefined, b: Uint8Array): boolean {
  if (!a) return false;
  const left = new Uint8Array(a);
  return left.length === b.length && left.every((value, i) => value === b[i]);
}

/**
 * This browser's Web Push subscription, as the chat's `PushDevice`. Where it cannot work it says
 * why (`support`): no Push API, or an iPhone or iPad where the chat is not on the Home Screen. The
 * worker that shows the notification is the app's own (`/sw.js`, registered by the root layout).
 */
export function createWebPushDevice(getEnv: () => PushEnv = browserEnv): PushDevice {
  async function registration(wait: boolean): Promise<ServiceWorkerRegistration | undefined> {
    const container = getEnv().navigator.serviceWorker;
    if (!container) return undefined;
    if (!wait) return container.getRegistration();
    return Promise.race([
      container.ready,
      new Promise<never>((_, reject) =>
        setTimeout(
          () =>
            reject(
              new Error(
                "The app's worker is not running (notifications need the installed or production app)."
              )
            ),
          WORKER_WAIT_MS
        )
      ),
    ]);
  }

  return {
    support(): PushSupport {
      const env = getEnv();
      if (isIos(env.navigator) && !isInstalled(env)) return "needs_install";
      if (!("serviceWorker" in env.navigator) || !env.hasPushManager || !env.notification) {
        return "unsupported";
      }
      return "supported";
    },

    permission() {
      return getEnv().notification?.permission ?? "denied";
    },

    async requestPermission() {
      const notification = getEnv().notification;
      return notification ? notification.requestPermission() : "denied";
    },

    async deviceId() {
      const subscription = await (await registration(false))?.pushManager.getSubscription();
      return subscription ? endpointHash(subscription.endpoint, getEnv().crypto) : null;
    },

    async subscribe(publicKey): Promise<PushSubscriptionData> {
      const env = getEnv();
      const reg = await registration(true);
      if (!reg) throw new Error("No service worker.");
      const key = base64UrlDecode(publicKey);
      let subscription = await reg.pushManager.getSubscription();
      // A subscription made for another key (the install's was replaced) cannot be reused.
      if (subscription && !sameKey(subscription.options.applicationServerKey, key)) {
        await subscription.unsubscribe();
        subscription = null;
      }
      subscription ??= await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: key,
      });
      return {
        endpoint: subscription.endpoint,
        p256dh: base64UrlEncode(subscription.getKey("p256dh")),
        auth: base64UrlEncode(subscription.getKey("auth")),
        label: deviceLabel(env.navigator.userAgent),
      };
    },

    async unsubscribe() {
      const subscription = await (await registration(false))?.pushManager.getSubscription();
      await subscription?.unsubscribe();
    },
  };
}

export const webPushDevice = createWebPushDevice();
