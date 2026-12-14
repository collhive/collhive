/**
 * Sociable tests for useChatEngine — the quiet note under an answer whose run
 * compacted earlier tool results: the live `response` frame's
 * flag and the stored answer's, on a reload.
 *
 * Reuses the exact same harness as useChatEngine.test.tsx:
 *   - real hook + real PlatformAdapter
 *   - FakeWebSocket as the only mocked seam
 *   - fetch faked for the init() calls (getTenantConfig, getMe)
 *
 * Each test boots the hook (WS open), starts a turn, then pushes the closing frame
 * through the fake socket and asserts what `suggestedPrompt` offers.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket — identical to the one in useChatEngine.test.tsx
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

  triggerFrame(frame: unknown) {
    const event = new MessageEvent("message", {
      data: JSON.stringify(frame),
    });
    this.onmessage?.(event);
  }

  triggerClose(code = 1000) {
    const event = new CloseEvent("close", { code, wasClean: code === 1000 });
    this.onclose?.(event);
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter builder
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

// ---------------------------------------------------------------------------
// Fake fetch — minimal valid responses for the three init() HTTP calls
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// Test wrapper
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

// ---------------------------------------------------------------------------
// Boot helper — waits until WS is open and returns the hook result + ws handle
// ---------------------------------------------------------------------------

async function bootHook(adapter: PlatformAdapter, opts?: Parameters<typeof useChatEngine>[1]) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut, opts), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, onSignOut, ws };
}

// ---------------------------------------------------------------------------
// Helper — start a turn by setting inputText and calling handleSend,
// then wait until the turn appears in the turns list.
// ---------------------------------------------------------------------------

async function startTurn(
  result: ReturnType<typeof renderHook<ReturnType<typeof useChatEngine>, unknown>>["result"]
) {
  await act(async () => {
    result.current.setInputText("hello");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await waitFor(() => expect(result.current.turns).toHaveLength(1));
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

function stored(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  extra: Record<string, unknown> = {}
) {
  return {
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-30T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    files: [],
    ...extra,
  };
}

describe("useChatEngine — compacted tool results note", () => {
  it("a response frame that says the run compacted marks the turn", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        content: "Here is the summary.",
        message_id: "a-1",
        tool_results_compacted: true,
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(result.current.turns[0].toolResultsCompacted).toBe(true);
  });

  it("an ordinary response leaves it off", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        content: "Done.",
        message_id: "a-1",
        tool_results_compacted: false,
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(result.current.turns[0].toolResultsCompacted).toBeUndefined();
  });

  it("a reload keeps the note: it is read from the stored answer, not from trace rows", async () => {
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        stored(1, "user", "Run the render"),
        stored(2, "assistant", "Rendered.", { tool_results_compacted: true, trace_events: [] }),
        stored(3, "user", "And again"),
        stored(4, "assistant", "Again.", { tool_results_compacted: false }),
      ] as never);
    });
    expect(result.current.turns.map((t) => t.toolResultsCompacted)).toEqual([true, undefined]);
  });

  it("an error reply never carries it", async () => {
    const { result } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.hydrateTurns([
        stored(1, "user", "Run the render"),
        stored(2, "assistant", "It failed.", { is_error: true, tool_results_compacted: true }),
      ] as never);
    });
    expect(result.current.turns[0].toolResultsCompacted).toBeUndefined();
  });

  it("a Continue's frame says nothing of it: the answer keeps the note", async () => {
    const booted = await bootHook(makeAdapter(), { conversationId: "conv-1" });
    await startTurn(booted.result);
    await act(async () => {
      booted.ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-1",
        personas: [],
      });
      booted.ws.triggerFrame({
        type: "response",
        content: "Half",
        cut_off: true,
        message_id: "a-1",
        user_message_id: "u-1",
        tool_results_compacted: true,
      });
    });
    await waitFor(() => expect(booted.result.current.turns[0].status).toBe("done"));
    const turnId = booted.result.current.turns[0].id;
    await act(async () => {
      booted.result.current.continueTurn(turnId);
    });
    await act(async () => {
      booted.ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "Half and the rest.",
        cut_off: false,
        message_id: "a-1",
      });
    });
    await waitFor(() => expect(booted.result.current.turns[0].status).toBe("done"));
    expect(booted.result.current.turns[0].responseText).toBe("Half and the rest.");
    expect(booted.result.current.turns[0].toolResultsCompacted).toBe(true);
  });
});
