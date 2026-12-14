/** A `trace_event` frame that names its own turn
 * (`turn_id`) lands on that turn: the first turn's title row arrives after
 * the turn ended, possibly while the employee's next turn runs.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the
 * WebSocket transport and `fetch` are faked.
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
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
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
    const json = (body: unknown) =>
      Promise.resolve(
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      );
    if (url.includes("/api/tenant/config")) {
      return json({
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      });
    }
    if (url.includes("/api/me")) {
      return json({
        id: "user-1",
        email: "user@example.com",
        display_name: "Test User",
        role: "user",
        can_debug: false,
      });
    }
    if (url.includes("/api/conversations/conv-1")) {
      return json({
        id: "conv-1",
        created_at: "2026-10-06T10:00:00Z",
        last_message_at: "2026-10-06T10:00:00Z",
        message_count: 0,
        title: null,
        personas: [],
        messages: [],
      });
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  }) as typeof globalThis.fetch;
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

async function boot() {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId: "conv-1" }), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  await act(async () => {
    ws.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, ws };
}

async function send(
  result: Awaited<ReturnType<typeof boot>>["result"],
  ws: FakeWebSocket,
  text: string
): Promise<string> {
  await act(async () => {
    result.current.setInputText(text);
  });
  await act(async () => {
    result.current.handleSend();
  });
  const sent = ws.sentFrames.filter((f) => "message" in f);
  return sent[sent.length - 1].client_turn_id as string;
}

const TITLE_ROW = {
  type: "trace_event",
  event_type: "llm_step_models",
  sequence: 900000,
  actor: "title_generator",
  payload: {
    purpose: "title_generation",
    models: [
      {
        display_name: "Title Model",
        identifier: "t",
        provider: null,
        role: "primary",
        calls: 1,
        retries: 0,
        failed: false,
      },
    ],
  },
};

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("useChatEngine — trace frames routed to their own turn", () => {
  it("lands the first turn's title row on turn 1 while turn 2 is running", async () => {
    const { result, ws } = await boot();
    const first = await send(result, ws, "hello");
    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: first, content: "hi there" });
    });
    const second = await send(result, ws, "and now?");
    expect(second).not.toBe(first);
    expect(result.current.turns[1].status).toBe("pending");

    await act(async () => {
      ws.triggerFrame({ ...TITLE_ROW, turn_id: first });
    });
    expect(result.current.turns[0].traceEvents.map((e) => e.event_type)).toEqual([
      "llm_step_models",
    ]);
    expect(result.current.turns[1].traceEvents).toEqual([]);
  });

  it("without a turn_id (an older server) a frame still goes to the current turn", async () => {
    const { result, ws } = await boot();
    const first = await send(result, ws, "hello");
    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: first, content: "hi there" });
    });
    await send(result, ws, "and now?");
    await act(async () => {
      ws.triggerFrame(TITLE_ROW);
    });
    expect(result.current.turns[0].traceEvents).toEqual([]);
    expect(result.current.turns[1].traceEvents).toHaveLength(1);
  });

  it("a turn_id no turn here has falls back to the current turn", async () => {
    const { result, ws } = await boot();
    await send(result, ws, "hello");
    await act(async () => {
      ws.triggerFrame({ ...TITLE_ROW, turn_id: "some-audit-id" });
    });
    expect(result.current.turns[0].traceEvents).toHaveLength(1);
  });
});
