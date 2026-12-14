/**
 * The web chat adapter's MCP OAuth consent popup.
 *
 * The callback's done page posts `{type: "collhive-oauth-callback", success,
 * server_id, claim_handle}` to its opener; the adapter hands the handle to the
 * engine, which claims it. Only a message from the callback page's own origin
 * (the authorize URL's redirect_uri) for this server counts.
 *
 * External seams mocked (and only these): `window.open` (the popup) and the
 * page's `postMessage` (a `MessageEvent` dispatched on `window`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { webAdapter } from "./adapter";
import { webThemeStore } from "./lib/theme";

const SID = "3f1c2b4a-0000-4000-8000-000000000001";
const CALLBACK_ORIGIN = "https://chat.example.com";
const AUTHORIZE =
  "https://idp.example.com/authorize?state=s&redirect_uri=" +
  encodeURIComponent(`${CALLBACK_ORIGIN}/api/oauth/mcp/${SID}/callback`);
const SUCCESS = {
  type: "collhive-oauth-callback",
  success: true,
  server_id: SID,
  claim_handle: "handle-1",
};

let popup: { closed: boolean };

function post(data: unknown, origin = CALLBACK_ORIGIN) {
  window.dispatchEvent(new MessageEvent("message", { data, origin }));
}

beforeEach(() => {
  popup = { closed: false };
  vi.stubGlobal(
    "open",
    vi.fn(() => popup)
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("webAdapter.openOAuthPopup", () => {
  it("resolves with the claim handle from the callback page's message", async () => {
    const result = webAdapter.openOAuthPopup(AUTHORIZE);
    post(SUCCESS);
    await expect(result).resolves.toEqual({
      closed: true,
      success: true,
      claimHandle: "handle-1",
    });
    expect(window.open).toHaveBeenCalledWith(AUTHORIZE, "_blank", expect.any(String));
  });

  it("ignores another origin's message and another server's callback", async () => {
    vi.useFakeTimers();
    const result = webAdapter.openOAuthPopup(AUTHORIZE);
    post(SUCCESS, "https://evil.example.com");
    post({ ...SUCCESS, server_id: "other" });
    popup.closed = true;
    vi.advanceTimersByTime(600);
    await expect(result).resolves.toEqual({ closed: true, success: false });
  });

  it("a failure message resolves unsuccessful, with no handle", async () => {
    const result = webAdapter.openOAuthPopup(AUTHORIZE);
    post({ type: "collhive-oauth-callback", success: false, server_id: SID, claim_handle: null });
    await expect(result).resolves.toEqual({ closed: true, success: false, claimHandle: null });
  });

  it("rejects when the popup is blocked", async () => {
    vi.stubGlobal(
      "open",
      vi.fn(() => null)
    );
    await expect(webAdapter.openOAuthPopup(AUTHORIZE)).rejects.toThrow(/Popup blocked/);
  });
});

// Presence of getThemeStorageKey is what turns on the settings
// menu's Theme group, and the key must be the one the root layout's
// bootstrap script reads.
describe("webAdapter.getThemeStorageKey", () => {
  it("returns the web chat's own key, the one the bootstrap script reads", () => {
    expect(webAdapter.getThemeStorageKey?.()).toBe("collhive_web_theme");
    expect(webAdapter.getThemeStorageKey?.()).toBe(webThemeStore.storageKey);
  });
});
