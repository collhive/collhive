/**
 * Sociable test: a reloaded conversation keeps a `tool_called` / `tool_confirm`
 * trace row's `arguments` through `hydrateTurns`, so the Detailed view
 * draws them exactly as it does live. Same harness as
 * useChatEngine.hydrateTurns.persona.test.tsx (real hook, FakeWebSocket, faked fetch).
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { describeToolCalled } from "./toolCallArgs";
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

describe("useChatEngine.hydrateTurns — tool call arguments on reload", () => {
  it("keeps the payload's arguments on tool_called and tool_confirm trace events", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());
    const args = { url: "https://rdap.org/domain/example.com", max_chars: 2000 };

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Look it up",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "Done.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "tool_called",
              sequence: 1,
              actor: "subagent",
              ts: "2025-01-01T00:00:01Z",
              payload: { tool: "fetch_page", arguments: args, mutating: false },
            },
            {
              event_type: "tool_confirm",
              sequence: 2,
              actor: "subagent",
              ts: "2025-01-01T00:00:02Z",
              payload: { tool: "fetch_page", outcome: "approved", arguments: args },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const events = result.current.turns[0]?.traceEvents ?? [];
    expect(events.map((e) => e.payload.arguments)).toEqual([args, args]);
    expect(describeToolCalled(events[0]?.payload as never)).toBe(
      "Called: fetch_page · url=https://rdap.org/domain/example.com max_chars=2000"
    );
  });
});
