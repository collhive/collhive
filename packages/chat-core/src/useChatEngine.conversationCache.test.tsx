/**
 * useChatEngine ties the conversation cache to the signed-in user
 * (emptied at sign-out and when the user changes) and can repaint settled
 * turns. Real hook, real adapter; only the WebSocket and fetch seams are faked.
 */

import type { ConversationDetail } from "@collhive/types";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import {
  cacheConversationDetail,
  clearConversationCache,
  peekCachedConversation,
} from "./conversationCache";
import type { Turn } from "./types";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      // ignore malformed
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter / fetch fakes
// ---------------------------------------------------------------------------

function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

function makeFakeFetch(userId = "user-1"): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            detailed_view_mode: "default_off",
            app_display_name: "CollHive",
            welcome_message: null,
            support_email: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: userId,
            email: "user@example.com",
            display_name: "Test User",
            role: "user",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

/** A controlled `conversationId`, switchable from the test. */
function useSwitchableEngine(initial: string | null, onSignOut: () => void = vi.fn()) {
  const [conversationId, setConversationId] = useState<string | null>(initial);
  const engine = useChatEngine(onSignOut, {
    conversationId,
    onConversationCreated: setConversationId,
  });
  return { ...engine, openConversation: setConversationId };
}

async function boot(initial: string | null = null, onSignOut: () => void = vi.fn()) {
  const { result } = renderHook(() => useSwitchableEngine(initial, onSignOut), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, ws: FakeWebSocket.lastInstance as FakeWebSocket };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

function detail(id: string): ConversationDetail {
  return { id, messages: [] } as unknown as ConversationDetail;
}

beforeEach(() => {
  localStorage.clear();
  clearConversationCache();
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine - the conversation cache follows the signed-in user", () => {
  it("signOut empties the cache, then signs out", async () => {
    const onSignOut = vi.fn();
    const { result } = await boot("conv-1", onSignOut);
    cacheConversationDetail(detail("conv-1"));
    await act(async () => {
      await result.current.signOut();
    });
    expect(peekCachedConversation("conv-1")).toBeNull();
    expect(onSignOut).toHaveBeenCalledOnce();
  });

  it("a different user signing in on the same page cannot paint the first user's conversations", async () => {
    const first = await boot("conv-1");
    cacheConversationDetail(detail("conv-1"));
    first.result.current.openConversation("conv-1");
    expect(peekCachedConversation("conv-1")).not.toBeNull();
    cleanup();
    FakeWebSocket.lastInstance = null;
    globalThis.fetch = makeFakeFetch("user-2");
    await boot("conv-1");
    expect(peekCachedConversation("conv-1")).toBeNull();
  });

  it("the same user booting again keeps the cache", async () => {
    await boot("conv-1");
    cacheConversationDetail(detail("conv-1"));
    cleanup();
    FakeWebSocket.lastInstance = null;
    await boot("conv-1");
    expect(peekCachedConversation("conv-1")).not.toBeNull();
  });

  it("restoreTurns paints the given turns and holds no turn in flight", async () => {
    const { result } = await boot("conv-1");
    const turns = [
      { id: "t1", status: "done", userText: "q", responseText: "a", traceEvents: [] },
    ] as unknown as Turn[];
    act(() => result.current.restoreTurns(turns));
    expect(result.current.turns.map((t) => t.id)).toEqual(["t1"]);
    expect(result.current.canSend).toBe(true);
  });
});
