/**
 * `hydrateTurns` must not silently drop an
 * assistant message that has no preceding `user` message in the SAME
 * conversation. A delivery thread's own delivered message is exactly this
 * shape (`_deliver_message` persists it directly — the ai_step's rendered
 * prompt is persisted onto the automation's MONITORING conversation
 * instead, never this one), and before this fix `hydrateTurns` built ZERO
 * turns for it: opening a fresh delivery thread with no follow-up yet
 * rendered as an empty conversation.
 *
 * Same harness as `useChatEngine.hydrateTurns.test.tsx` (real hook, real
 * PlatformAdapter, FakeWebSocket, faked fetch) — hydrateTurns is called
 * directly on `result.current`.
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
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(_data: string) {}
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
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
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine.hydrateTurns — delivery-thread messages", () => {
  it("an assistant-only message with no preceding user message still becomes a turn", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "Daily digest — 24 Aug",
          created_at: "2026-08-24T09:00:00Z",
          images: [],
          automation_run_id: "run-1",
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn.userText).toBe("");
    expect(turn.responseText).toBe("Daily digest — 24 Aug");
    expect(turn.automationRunId).toBe("run-1");
    expect(turn.createdAt).toBe("2026-08-24T09:00:00Z");
  });

  it("a delivery message followed by a real follow-up pair produces two, correctly ordered turns", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "Daily digest — 24 Aug",
          created_at: "2026-08-24T09:00:00Z",
          images: [],
          automation_run_id: "run-1",
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "user",
          content: "Which of these has an open support ticket?",
          created_at: "2026-08-24T09:05:00Z",
          images: [],
        },
        {
          id: "msg-3",
          sequence: 3,
          role: "assistant",
          content: "Meridian has one open ticket.",
          created_at: "2026-08-24T09:05:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(2));
    expect(result.current.turns[0].userText).toBe("");
    expect(result.current.turns[0].responseText).toBe("Daily digest — 24 Aug");
    expect(result.current.turns[1].userText).toBe("Which of these has an open support ticket?");
    expect(result.current.turns[1].responseText).toBe("Meridian has one open ticket.");
  });

  it("an error-flagged delivery-only message still surfaces as an error turn, not silently dropped", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "generic sanitized error text",
          created_at: "2026-08-24T09:00:00Z",
          images: [],
          automation_run_id: "run-1",
          is_error: true,
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn.status).toBe("error");
    expect(turn.errorDetail).toBe("generic sanitized error text");
  });
});
