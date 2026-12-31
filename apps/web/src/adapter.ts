import { openOAuthPopupAndAwaitHandle } from "@collhive/api-client";
import type { DeclinedConsents, GrantedLocalConsent, PlatformAdapter } from "@collhive/chat-ui";
import { WEB_THEME_STORAGE_KEY } from "./lib/theme";
import { webPushDevice } from "./lib/webPush";

const DECLINED_KEY = "collhive:declined-consents";

// Origin where the backend serves its API — the fallback for the OAuth callback
// page's origin when an authorize URL carries no readable redirect_uri.
// In same-origin deployments (production) this equals window.location.origin.
function backendOrigin(): string {
  return (
    process.env.NEXT_PUBLIC_BACKEND_URL ??
    (typeof window !== "undefined" ? window.location.origin : "")
  );
}

const authListeners = new Set<(token: string | null) => void>();

function readDeclined(): DeclinedConsents {
  if (typeof window === "undefined") return {};
  try {
    return JSON.parse(window.localStorage.getItem(DECLINED_KEY) ?? "{}");
  } catch {
    return {};
  }
}

function writeDeclined(d: DeclinedConsents): void {
  window.localStorage.setItem(DECLINED_KEY, JSON.stringify(d));
}

export const webAdapter: PlatformAdapter = {
  async getAuthToken() {
    // Auth is via session cookie — no Bearer token for the web app.
    return null;
  },

  async getAppVersion() {
    return "web-latest";
  },

  onAuthChange(cb) {
    authListeners.add(cb);
    return () => authListeners.delete(cb);
  },

  // The shared popup-and-message loop (also the admin portal's);
  // it resolves with the done page's one-time claim handle, which the engine
  // claims (finishOAuthConsent) — nothing is stored until then.
  async openOAuthPopup(authorizeUrl) {
    return openOAuthPopupAndAwaitHandle(authorizeUrl, {
      features: "popup,width=600,height=800,top=100,left=100,noopener=no",
      blockedMessage: `Popup blocked. To connect, allow popups for ${window.location.origin} in your browser's address bar, then try again.`,
      fallbackOrigin: backendOrigin(),
    });
  },

  async getDeclinedConsents() {
    return readDeclined();
  },

  async setDeclinedConsent(serverId, serverName) {
    const d = readDeclined();
    d[serverId] = { declined_at: new Date().toISOString(), server_name: serverName };
    writeDeclined(d);
  },

  async clearDeclinedConsent(serverId) {
    const d = readDeclined();
    delete d[serverId];
    writeDeclined(d);
  },

  getWorkspaceUrl() {
    return (
      process.env.NEXT_PUBLIC_BACKEND_URL ??
      (typeof window !== "undefined" ? window.location.origin : "")
    );
  },

  async getGrantedLocalConsents(): Promise<GrantedLocalConsent[]> {
    // Web has no local MCP relay — always empty.
    return [];
  },

  async revokeLocalConsent(_serverId: string): Promise<void> {
    // No-op on web (no local consents to revoke).
  },

  // The settings menu's Theme group; the root layout's
  // bootstrap script reads the same key before first paint.
  getThemeStorageKey() {
    return WEB_THEME_STORAGE_KEY;
  },

  // This browser's Web Push subscription (the settings menu's Notifications item).
  push: webPushDevice,

  getCsrfToken() {
    if (typeof document === "undefined") return null;
    return (
      document.cookie
        .split("; ")
        .find((row) => row.startsWith("collhive_csrf="))
        ?.split("=")[1] ?? null
    );
  },
};
