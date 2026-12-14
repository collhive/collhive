/**
 * useChatEngine.hydrateTurns - a stored message the server could not decrypt
 * (`MessageOut.unreadable`, empty content) becomes a turn flagged
 * `userUnreadable` / `responseUnreadable`, so the bubble draws its quiet note.
 * Same harness as useChatEngine.hydrateTurns.persona.test.tsx.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { canContinue, canOfferRetry } from "./retry";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket (identical to useChatEngine.hydrateTurns.test.tsx)
// ---------------------------------------------------------------------------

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
}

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

function makeFakeFetch(): typeof globalThis.fetch {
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
            id: "user-1",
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

async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  return { result };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine.hydrateTurns - unreadable messages", () => {
  it("flags an unreadable answer and keeps the readable prompt", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "m1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "m2",
          sequence: 2,
          role: "assistant",
          content: "",
          unreadable: true,
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn?.userText).toBe("hello");
    expect(turn?.userUnreadable).toBeUndefined();
    expect(turn?.responseUnreadable).toBe(true);
    expect(turn?.responseText).toBe("");
  });

  it("flags an unreadable prompt", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "m1",
          sequence: 1,
          role: "user",
          content: "",
          unreadable: true,
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "m2",
          sequence: 2,
          role: "assistant",
          content: "An answer.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn?.userUnreadable).toBe(true);
    expect(turn?.responseUnreadable).toBeUndefined();
    expect(turn?.responseText).toBe("An answer.");
  });

  it("keeps an unreadable cut-off answer cut off: Retry stays, Continue goes", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "m1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
          retry: { allowed: true, running: false, wrote_tools: [] },
        },
        {
          id: "m2",
          sequence: 2,
          role: "assistant",
          content: "",
          unreadable: true,
          cut_off: true,
          cut_off_reason: "length",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn?.responseUnreadable).toBe(true);
    expect(turn?.cutOff).toBe(true);
    expect(turn?.cutOffReason).toBe("length");
    expect(turn && canOfferRetry(turn)).toBe(true);
    expect(turn && canContinue(turn)).toBe(false);
  });
});
