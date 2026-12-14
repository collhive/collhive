/**
 * Sociable tests for useChatEngine.hydrateTurns — rebuilding `Turn.persona`
 * from the persisted `group_routed` trace event on reload.
 *
 * Before this fix, `hydrateTurns` always set `persona: null` — a reloaded
 * turn showed the consult_persona handoff divider but no
 * persona pill, even though the same `group_routed` event the LIVE
 * `"routed"` WS-frame handler builds the pill from comes back unconditionally
 * on every `GET /api/conversations/{id}` response.
 *
 * Uses the same harness as useChatEngine.hydrateTurns.consult.test.tsx (real
 * hook, real PlatformAdapter, FakeWebSocket, faked fetch). `hydrateTurns` is
 * called directly on `result.current`.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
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

describe("useChatEngine.hydrateTurns — rebuilding Turn.persona on reload", () => {
  it("a persisted group_routed event rebuilds the pill straight from its persona fields", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Where do we stand on the Meridian renewal?",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "The balance is outstanding.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "group_routed",
              sequence: 1,
              actor: "supervisor",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                persona_id: "persona-b",
                persona_name: "Finance",
                persona_icon_url: "https://example.com/finance.png",
                skill_id: "skill-renewals",
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.persona).toEqual({
      name: "Finance",
      iconUrl: "https://example.com/finance.png",
      description: null,
    });
  });

  it("a group_routed event with no persona_icon_url yields a pill with a null icon", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "hi",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "group_routed",
              sequence: 1,
              actor: "supervisor",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                persona_id: "persona-z",
                persona_name: "Research",
                skill_id: "skill-z",
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.persona).toEqual({
      name: "Research",
      iconUrl: null,
      description: null,
    });
  });

  it("no group_routed trace event → no persona pill", async () => {
    globalThis.fetch = makeFakeFetch();
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "Sure, here's your calendar for today.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.persona).toBeNull();
  });
});
