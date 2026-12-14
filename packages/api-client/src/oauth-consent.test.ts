/**
 * The shared MCP OAuth consent claim helpers — one place for web
 * chat, desktop, mobile and the admin portal.
 *
 * External seam mocked: fetch (outbound HTTP). Everything else is real:
 * makeHttp, createClient, the parsers and `finishOAuthConsent` driving the
 * real `claimOAuthConsent`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createClient } from "./index";
import {
  claimHandleFromUrl,
  finishOAuthConsent,
  oauthCallbackOrigin,
  oauthServerIdFromAuthorizeUrl,
  openOAuthPopupAndAwaitHandle,
  readOAuthCallbackMessage,
} from "./oauth-consent";

const SID = "3f1c2b4a-0000-4000-8000-000000000001";
const AUTHORIZE =
  "https://idp.example.com/authorize?response_type=code&client_id=c&state=s&redirect_uri=" +
  encodeURIComponent(`https://chat.example.com/api/oauth/mcp/${SID}/callback`);

function respond(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function client(fetchMock: ReturnType<typeof vi.fn>) {
  return createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
}

describe("readOAuthCallbackMessage", () => {
  it("reads the handle from the callback page's message", () => {
    expect(
      readOAuthCallbackMessage(
        { type: "collhive-oauth-callback", success: true, server_id: SID, claim_handle: "h-1" },
        SID
      )
    ).toEqual({ success: true, claimHandle: "h-1" });
  });

  it("is not a success without a handle, and a failure message stays one", () => {
    expect(
      readOAuthCallbackMessage(
        { type: "collhive-oauth-callback", success: true, server_id: SID },
        SID
      )
    ).toEqual({ success: false, claimHandle: null });
    expect(
      readOAuthCallbackMessage(
        { type: "collhive-oauth-callback", success: false, server_id: SID, claim_handle: null },
        SID
      )
    ).toEqual({ success: false, claimHandle: null });
  });

  it("ignores other messages and another server's callback", () => {
    expect(readOAuthCallbackMessage({ type: "something-else" }, SID)).toBeNull();
    expect(readOAuthCallbackMessage("collhive-oauth-callback", SID)).toBeNull();
    expect(
      readOAuthCallbackMessage(
        { type: "collhive-oauth-callback", success: true, server_id: "other", claim_handle: "h" },
        SID
      )
    ).toBeNull();
    // No server id known: any server's callback counts.
    expect(
      readOAuthCallbackMessage(
        { type: "collhive-oauth-callback", success: true, server_id: "other", claim_handle: "h" },
        null
      )
    ).toEqual({ success: true, claimHandle: "h" });
  });
});

describe("claimHandleFromUrl", () => {
  it("reads the handle from the fragment — desktop's done page, mobile's return URL", () => {
    expect(
      claimHandleFromUrl(`https://chat.example.com/api/oauth/mcp/${SID}/done#collhive_claim=abc_-1`)
    ).toBe("abc_-1");
    expect(claimHandleFromUrl("collhive://oauth-done?status=ready#collhive_claim=xyz")).toBe("xyz");
  });

  it("never reads it from the query, and null without one", () => {
    expect(claimHandleFromUrl("collhive://oauth-done?status=ready&collhive_claim=xyz")).toBeNull();
    expect(claimHandleFromUrl("collhive://oauth-done?status=error")).toBeNull();
    expect(claimHandleFromUrl("not a url")).toBeNull();
  });
});

describe("authorize URL helpers", () => {
  it("reads the server id and the callback origin from redirect_uri", () => {
    expect(oauthServerIdFromAuthorizeUrl(AUTHORIZE)).toBe(SID);
    expect(oauthCallbackOrigin(AUTHORIZE)).toBe("https://chat.example.com");
  });

  it("is null without a redirect_uri", () => {
    expect(oauthServerIdFromAuthorizeUrl("https://idp.example.com/authorize")).toBeNull();
    expect(oauthCallbackOrigin("nonsense")).toBeNull();
  });
});

describe("finishOAuthConsent + claimOAuthConsent", () => {
  it("claims the handle: POST /api/oauth/consents/claim {handle}", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(respond(200, { mcp_server_id: SID, mcp_server_display_name: "Slack" }));
    const c = client(fetchMock);

    const outcome = await finishOAuthConsent((h) => c.claimOAuthConsent(h), {
      success: true,
      claimHandle: "h-1",
    });

    expect(outcome).toEqual({ status: "connected" });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/oauth/consents/claim");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ handle: "h-1" });
  });

  it("a refused claim is claim_failed with the server's message", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      respond(400, {
        detail: { code: "consent_claim_invalid", message: "Start the connection again." },
      })
    );
    const c = client(fetchMock);

    await expect(
      finishOAuthConsent((h) => c.claimOAuthConsent(h), { success: true, claimHandle: "h" })
    ).resolves.toEqual({ status: "claim_failed", message: "Start the connection again." });
  });

  it("any other failure is claim_failed with the generic message", async () => {
    const outcome = await finishOAuthConsent(() => Promise.reject(new Error("offline")), {
      success: true,
      claimHandle: "h",
    });
    expect(outcome.status).toBe("claim_failed");
    expect(outcome.status === "claim_failed" && outcome.message).toMatch(/update the app/);
  });

  it("no claim at all when the consent did not complete, or no handle came back", async () => {
    const claim = vi.fn();
    await expect(finishOAuthConsent(claim, { success: false })).resolves.toEqual({
      status: "not_completed",
    });
    const noHandle = await finishOAuthConsent(claim, { success: true, claimHandle: null });
    expect(noHandle.status).toBe("claim_failed");
    expect(claim).not.toHaveBeenCalled();
  });
});

describe("openOAuthPopupAndAwaitHandle — the web chat and admin popup loop", () => {
  // External seams: the browser window (`window.open`, its message events)
  // and the popup. A tiny EventTarget stands in for `window` in this node env.
  type FakePopup = { closed: boolean; location: { href: string }; close: () => void };
  let fakeWindow: EventTarget & { open: ReturnType<typeof vi.fn> };
  let popup: FakePopup;

  function post(data: unknown, origin = "https://chat.example.com") {
    fakeWindow.dispatchEvent(new MessageEvent("message", { data, origin }));
  }

  const SUCCESS = {
    type: "collhive-oauth-callback",
    success: true,
    server_id: SID,
    claim_handle: "h-1",
  };

  beforeEach(() => {
    vi.useFakeTimers();
    popup = {
      closed: false,
      location: { href: "" },
      close: vi.fn(() => {
        popup.closed = true;
      }),
    };
    fakeWindow = Object.assign(new EventTarget(), { open: vi.fn(() => popup) });
    vi.stubGlobal("window", fakeWindow);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("opens the popup itself and resolves with the handle from the callback's origin", async () => {
    const result = openOAuthPopupAndAwaitHandle(AUTHORIZE, { features: "popup" });
    expect(fakeWindow.open).toHaveBeenCalledWith(AUTHORIZE, "_blank", "popup");
    post(SUCCESS, "https://evil.example.com"); // ignored
    post({ ...SUCCESS, server_id: "other" }); // ignored
    post(SUCCESS);
    await expect(result).resolves.toEqual({ closed: true, success: true, claimHandle: "h-1" });
  });

  it("navigates a popup the caller opened, and a closed popup is unsuccessful", async () => {
    const result = openOAuthPopupAndAwaitHandle(AUTHORIZE, {
      popup: popup as unknown as Window,
      serverId: SID,
    });
    expect(popup.location.href).toBe(AUTHORIZE);
    expect(fakeWindow.open).not.toHaveBeenCalled();
    popup.closed = true;
    vi.advanceTimersByTime(600);
    await expect(result).resolves.toEqual({ closed: true, success: false });
  });

  it("rejects a blocked popup with the caller's message", async () => {
    fakeWindow.open.mockReturnValue(null);
    await expect(
      openOAuthPopupAndAwaitHandle(AUTHORIZE, { blockedMessage: "Popup blocked. Allow it." })
    ).rejects.toThrow("Popup blocked. Allow it.");
  });

  it("refuses a non-http(s) authorize URL, closing a supplied popup", async () => {
    await expect(
      openOAuthPopupAndAwaitHandle("javascript:alert(1)", { popup: popup as unknown as Window })
    ).rejects.toThrow("Refused to open a non-http(s) authorize URL.");
    expect(popup.close).toHaveBeenCalled();
    expect(popup.location.href).toBe("");
  });

  it("uses the fallback origin only when the authorize URL has no redirect_uri", async () => {
    const result = openOAuthPopupAndAwaitHandle("https://idp.example.com/authorize?state=s", {
      fallbackOrigin: "https://backend.example.com",
    });
    post(SUCCESS); // wrong origin for the fallback
    post({ ...SUCCESS, server_id: "any" }, "https://backend.example.com");
    await expect(result).resolves.toMatchObject({ success: true, claimHandle: "h-1" });
  });
});
