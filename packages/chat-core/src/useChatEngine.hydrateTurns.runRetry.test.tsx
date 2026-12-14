/**
 * Sociable tests for useChatEngine.hydrateTurns — `run_retry`: a
 * failed automation run's last delivery-thread message carries what ↻ Retry
 * and Continue of that run offer, and hydrates onto its turn as
 * `Turn.runRetry`; every other message hydrates without it.
 *
 * Same harness as useChatEngine.hydrateTurns.automationRunId.test.tsx.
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

describe("useChatEngine.hydrateTurns — run_retry", () => {
  it("maps a failed run's message onto Turn.runRetry; others have none", async () => {
    const { result } = await bootHook(makeAdapter());
    const RUN = "11111111-1111-1111-1111-111111111111";

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "Your digest.",
          created_at: "2026-07-14T08:00:00Z",
          images: [],
          automation_run_id: "22222222-2222-2222-2222-222222222222",
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "Automation could not complete.",
          created_at: "2026-07-14T09:00:00Z",
          images: [],
          automation_run_id: RUN,
          run_retry: {
            automation_id: "auto-1",
            run_id: RUN,
            can_retry: true,
            can_continue: true,
            wrote: true,
            wrote_tools: ["chat delivery"],
          },
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(2));
    expect(result.current.turns[0].runRetry).toBeUndefined();
    expect(result.current.turns[1].runRetry).toEqual({
      automationId: "auto-1",
      runId: RUN,
      canRetry: true,
      canContinue: true,
      wroteTools: ["chat delivery"],
    });
  });

  it("a Retry-only run (edited since, or no tool call) has canContinue false", async () => {
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "Automation could not complete.",
          created_at: "2026-07-14T09:00:00Z",
          images: [],
          automation_run_id: "33333333-3333-3333-3333-333333333333",
          run_retry: {
            automation_id: "auto-1",
            run_id: "33333333-3333-3333-3333-333333333333",
            can_retry: true,
            can_continue: false,
            wrote: false,
            wrote_tools: [],
          },
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0].runRetry).toMatchObject({ canRetry: true, canContinue: false });
  });

  it("a run that wrote but whose writes cannot be named asks the generic question (null)", async () => {
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "assistant",
          content: "Automation could not complete.",
          created_at: "2026-07-14T09:00:00Z",
          images: [],
          automation_run_id: "44444444-4444-4444-4444-444444444444",
          run_retry: {
            automation_id: "auto-1",
            run_id: "44444444-4444-4444-4444-444444444444",
            can_retry: true,
            can_continue: false,
            wrote: true,
            wrote_tools: [],
          },
        },
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0].runRetry?.wroteTools).toBeNull();
  });
});
