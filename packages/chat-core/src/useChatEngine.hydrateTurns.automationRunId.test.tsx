/**
 * Sociable tests for useChatEngine.hydrateTurns — automation_run_id mapping.
 *
 * Verifies that a MessageOut pair carrying `automation_run_id` hydrates into a
 * Turn with `automationRunId` set (and `createdAt` taken from the user
 * message's timestamp) so ChatScreen's RunDivider can key off it, and that
 * ordinary history (no automation_run_id) hydrates with `automationRunId`
 * left null/undefined.
 *
 * Same harness as useChatEngine.hydrateTurns.test.tsx.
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
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine.hydrateTurns — automation_run_id", () => {
  it("a run's user+assistant pair hydrates with matching automationRunId and createdAt", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Summarise my unread emails",
          created_at: "2026-07-14T08:00:00Z",
          images: [],
          automation_run_id: "11111111-1111-1111-1111-111111111111",
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "You have 3 unread emails.",
          created_at: "2026-07-14T08:00:02Z",
          images: [],
          automation_run_id: "11111111-1111-1111-1111-111111111111",
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn.automationRunId).toBe("11111111-1111-1111-1111-111111111111");
    expect(turn.createdAt).toBe("2026-07-14T08:00:00Z");
  });

  it("two distinct runs hydrate into two turns with different automationRunId", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Summarise my unread emails",
          created_at: "2026-07-14T08:00:00Z",
          images: [],
          automation_run_id: "run-1",
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "You have 3 unread emails.",
          created_at: "2026-07-14T08:00:02Z",
          images: [],
          automation_run_id: "run-1",
        },
        {
          id: "msg-3",
          sequence: 3,
          role: "user",
          content: "Summarise my unread emails",
          created_at: "2026-07-15T08:00:00Z",
          images: [],
          automation_run_id: "run-2",
        },
        {
          id: "msg-4",
          sequence: 4,
          role: "assistant",
          content: "You have 0 unread emails.",
          created_at: "2026-07-15T08:00:02Z",
          images: [],
          automation_run_id: "run-2",
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(2));
    expect(result.current.turns[0].automationRunId).toBe("run-1");
    expect(result.current.turns[1].automationRunId).toBe("run-2");
  });

  it("ordinary history with no automation_run_id hydrates with automationRunId falsy", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Hello",
          created_at: "2026-07-14T08:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "Hi there!",
          created_at: "2026-07-14T08:00:02Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0].automationRunId).toBeFalsy();
  });
});
