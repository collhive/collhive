/**
 * The chat engine claims a completed MCP OAuth consent.
 *
 * The consent window (any platform's adapter) only hands back a one-time
 * claim handle; the engine claims it through the shared `finishOAuthConsent`
 * (`POST /api/oauth/consents/claim`) and only then retries the turn
 * (behaviour unchanged). A refused claim is not a decline: the turn keeps its
 * inline Connect button with the server's message, nothing is marked
 * declined, nothing is resent.
 *
 * Sociable: the real `useChatEngine`, a real adapter; only the WebSocket and
 * `fetch` seams are faked.
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: unknown[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      this.sentFrames.push(data);
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }

  triggerClose(code = 1000) {
    this.onclose?.(new CloseEvent("close", { code, wasClean: code === 1000 }));
  }
}

type ClaimReply = { status: number; body: unknown };

let claimReply: ClaimReply;
let claimBodies: unknown[];

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const json = (body: unknown, status = 200) =>
      Promise.resolve(
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        })
      );
    if (url.includes("/api/tenant/config")) {
      return json({ detailed_view_mode: "default_off", app_display_name: "CollHive" });
    }
    if (url.includes("/api/me")) {
      return json({ id: "user-1", email: "u@example.com", display_name: "U", role: "user" });
    }
    if (url.includes("/api/oauth/consents/claim") && init?.method === "POST") {
      claimBodies.push(JSON.parse(String(init.body)));
      return json(claimReply.body, claimReply.status);
    }
    if (url.includes("/declined")) return json({});
    return json({ detail: "not found" }, 404);
  }) as typeof globalThis.fetch;
}

function makeAdapter(popup: Awaited<ReturnType<PlatformAdapter["openOAuthPopup"]>>) {
  const adapter: PlatformAdapter = {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: vi.fn(() => Promise.resolve(popup)),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: vi.fn(() => Promise.resolve()),
    clearDeclinedConsent: vi.fn(() => Promise.resolve()),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
  return adapter;
}

async function bootAndPause(adapter: PlatformAdapter) {
  const { result } = renderHook(() => useChatEngine(vi.fn()), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>
    ),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  await act(async () => {
    result.current.setInputText("post the summary to Slack");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await act(async () => {
    ws.triggerFrame({
      type: "needs_consent",
      mcp_server_id: "srv-1",
      mcp_server_name: "Slack",
      reason: "initial",
      authorize_url: "https://idp.example.com/authorize",
      state: "s",
      user_message_id: "msg-1",
    });
  });
  return { result, ws };
}

function chatFrames(ws: FakeWebSocket) {
  return ws.sentFrames.filter(
    (f): f is Record<string, unknown> => typeof f === "object" && f !== null && "message" in f
  );
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  claimBodies = [];
  claimReply = { status: 200, body: { mcp_server_id: "srv-1", mcp_server_display_name: "Slack" } };
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine — claiming a completed OAuth consent", () => {
  it("claims the handle, then resends the paused prompt", async () => {
    const adapter = makeAdapter({ closed: true, success: true, claimHandle: "handle-abc" });
    const { ws } = await bootAndPause(adapter);

    await waitFor(() => expect(chatFrames(ws)).toHaveLength(2));
    expect(claimBodies).toEqual([{ handle: "handle-abc" }]);
    expect(chatFrames(ws)[1].retry_of).toBe("msg-1");
    expect(adapter.clearDeclinedConsent).toHaveBeenCalledWith("srv-1");
    expect(adapter.setDeclinedConsent).not.toHaveBeenCalled();
  });

  it("a refused claim keeps the Connect prompt with the server's message — no decline, no resend", async () => {
    claimReply = {
      status: 400,
      body: {
        detail: {
          code: "consent_claim_invalid",
          message: "This connection could not be finished. Start the connection again.",
        },
      },
    };
    const adapter = makeAdapter({ closed: true, success: true, claimHandle: "stolen" });
    const { result, ws } = await bootAndPause(adapter);

    await waitFor(() => expect(claimBodies).toHaveLength(1));
    await waitFor(() => expect(result.current.turns[0].status).toBe("consent_declined"));
    const turn = result.current.turns[0];
    expect(turn.consentState?.type).toBe("needs_consent"); // the inline Connect button
    expect(turn.errorDetail).toBe(
      "Couldn't finish connecting to Slack. This connection could not be finished. Start the connection again."
    );
    expect(adapter.setDeclinedConsent).not.toHaveBeenCalled();
    expect(chatFrames(ws)).toHaveLength(1);
    expect(result.current.inputDisabled).toBe(false);
  });

  it("a window that reports success without a handle stores nothing and says so", async () => {
    const adapter = makeAdapter({ closed: true, success: true });
    const { result, ws } = await bootAndPause(adapter);

    await waitFor(() => expect(result.current.turns[0].status).toBe("consent_declined"));
    expect(claimBodies).toEqual([]);
    expect(result.current.turns[0].errorDetail).toMatch(/^Couldn't finish connecting to Slack\./);
    expect(result.current.turns[0].errorDetail).toMatch(/update the app/);
    expect(chatFrames(ws)).toHaveLength(1);
  });

  it("a window closed first is a decline, as before — nothing claimed", async () => {
    const adapter = makeAdapter({ closed: true, success: false });
    const { result } = await bootAndPause(adapter);

    await waitFor(() => expect(result.current.turns[0].status).toBe("consent_declined"));
    expect(claimBodies).toEqual([]);
    expect(adapter.setDeclinedConsent).toHaveBeenCalledWith("srv-1", "Slack");
    expect(result.current.turns[0].errorDetail).toBe("Connection cancelled. Ask again to retry.");
  });
});
