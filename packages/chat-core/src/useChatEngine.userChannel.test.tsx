/**
 * The user channel in the headless engine: the frames
 * the server sends about all of the user's conversations reach the host through
 * `onUserChannelFrame` and never touch the turn on screen; `markSeen` sends
 * `conversation_seen` over the open socket and over REST when it is down.
 *
 * Sociable: the real `useChatEngine`; only the WebSocket transport and `fetch`
 * are faked.
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import type { UserChannelFrame } from "./conversationActivity";
import { useChatEngine } from "./useChatEngine";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly sentFrames: Record<string, unknown>[] = [];
  constructor(readonly url: string) {
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sentFrames.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
  framesOfType(type: string) {
    return this.sentFrames.filter((f) => f.type === type);
  }
}

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
}

const seenCalls: string[] = [];

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const json = (body: unknown) =>
      Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    if (url.includes("/api/tenant/config")) {
      return json({
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      });
    }
    if (url.includes("/api/me")) {
      return json({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" });
    }
    if (url.match(/\/api\/conversations\/[^/]+\/seen$/) && init?.method === "POST") {
      seenCalls.push(url);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  }) as typeof globalThis.fetch;
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

async function boot(onUserChannelFrame: (f: UserChannelFrame) => void, open = true) {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { onUserChannelFrame }), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  if (open) {
    await act(async () => {
      ws.triggerOpen();
    });
    await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  }
  // The client the engine REST-falls back to is ready once /api/me answered.
  await waitFor(() => expect(result.current.readyClient).not.toBeNull());
  return { result, ws };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  seenCalls.length = 0;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine — the user channel", () => {
  it("hands every user-channel frame to the host and leaves the open turn alone", async () => {
    const received: UserChannelFrame[] = [];
    const { result, ws } = await boot((f) => received.push(f));
    const frames = [
      { type: "conversation_activity", conversation_id: "c1", activity: "busy" },
      { type: "conversation_seen", conversation_id: "c1" },
      { type: "conversation_added", conversation_id: "c2" },
      { type: "conversation_renamed", conversation_id: "c2", title: "Mine" },
      { type: "conversation_title_updated", conversation_id: "c2", title: "Generated" },
      { type: "conversation_deleted", conversation_id: "c2" },
    ];
    await act(async () => {
      for (const f of frames) ws.triggerFrame(f);
    });
    expect(received).toEqual(frames);
    expect(result.current.turns).toEqual([]);
  });

  it("does not take the sending socket's own conversation_created for the user channel", async () => {
    const received: UserChannelFrame[] = [];
    const created: string[] = [];
    const { result } = renderHook(
      () =>
        useChatEngine(vi.fn(), {
          onUserChannelFrame: (f) => received.push(f),
          onConversationCreated: (id) => created.push(id),
        }),
      { wrapper: wrapper(makeAdapter()) }
    );
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    await act(async () => {
      ws.triggerOpen();
    });
    await waitFor(() => expect(result.current.wsStatus).toBe("open"));
    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "c9", personas: [] });
    });
    expect(created).toEqual(["c9"]);
    expect(received).toEqual([]);
  });

  it("markSeen sends conversation_seen over the open socket", async () => {
    const { result, ws } = await boot(() => {});
    act(() => result.current.markSeen("c1"));
    expect(ws.framesOfType("conversation_seen")).toEqual([
      { type: "conversation_seen", conversation_id: "c1" },
    ]);
    expect(seenCalls).toEqual([]);
  });

  it("markSeen falls back to REST when the socket is not open", async () => {
    const { result, ws } = await boot(() => {}, false);
    act(() => result.current.markSeen("c1"));
    await waitFor(() => expect(seenCalls).toHaveLength(1));
    expect(seenCalls[0]).toContain("/api/conversations/c1/seen");
    expect(ws.framesOfType("conversation_seen")).toEqual([]);
  });
});
