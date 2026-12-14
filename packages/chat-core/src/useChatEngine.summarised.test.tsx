/**
 * The thread's "Earlier messages were summarised" line: the
 * `summarised` frame marks the turn that first summarised (once) and moves
 * `summaryVersion` on every update; a reloaded conversation marks the prompt the
 * server flags (`MessageOut.summary_note`); "Show summary" reads the text from
 * `GET /api/conversations/{id}/summary`.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the
 * WebSocket transport and `fetch` are faked.
 */

import type { MessageOut } from "@collhive/types";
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
    if (url.includes("/api/conversations/conv-1/summary")) {
      return json({ text: "They are planning the launch.", updated_at: "2026-10-29T10:00:00Z" });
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

function message(sequence: number, role: "user" | "assistant", extra: object = {}): MessageOut {
  return {
    id: `m-${sequence}`,
    sequence,
    role,
    content: role === "user" ? "a question" : "an answer",
    created_at: "2026-10-29T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
    ...extra,
  } as MessageOut;
}

describe("useChatEngine - the summarised line", () => {
  it("marks the turn that first summarised, once, and moves the version every time", async () => {
    const { result, ws } = await boot();
    const first = await send(result, ws, "hello");
    expect(result.current.summaryVersion).toBe(0);
    await act(async () => {
      ws.triggerFrame({ type: "summarised", turn_id: first, first: true });
      ws.triggerFrame({ type: "response", turn_id: first, content: "hi there" });
    });
    expect(result.current.turns[0].summaryNote).toBe(true);
    expect(result.current.summaryVersion).toBe(1);

    const second = await send(result, ws, "and now?");
    await act(async () => {
      ws.triggerFrame({ type: "summarised", turn_id: second, first: false });
      ws.triggerFrame({ type: "response", turn_id: second, content: "again" });
    });
    // Updated, not repeated: the second turn draws no line of its own.
    expect(result.current.turns[1].summaryNote).toBeUndefined();
    expect(result.current.turns[0].summaryNote).toBe(true);
    expect(result.current.summaryVersion).toBe(2);
  });

  it("without a turn_id the current turn takes the line", async () => {
    const { result, ws } = await boot();
    await send(result, ws, "hello");
    await act(async () => {
      ws.triggerFrame({ type: "summarised", first: true });
    });
    expect(result.current.turns[0].summaryNote).toBe(true);
  });

  it("a reloaded conversation marks the prompt the server flags", async () => {
    const { result } = await boot();
    await act(async () => {
      result.current.hydrateTurns([
        message(1, "user"),
        message(2, "assistant"),
        message(3, "user", { summary_note: true }),
        message(4, "assistant"),
        message(5, "user"),
        message(6, "assistant"),
      ]);
    });
    expect(result.current.turns.map((t) => t.summaryNote)).toEqual([undefined, true, undefined]);
  });

  it("reads the summary text of the open conversation", async () => {
    const { result } = await boot();
    await expect(result.current.loadSummary()).resolves.toBe("They are planning the launch.");
  });
});
