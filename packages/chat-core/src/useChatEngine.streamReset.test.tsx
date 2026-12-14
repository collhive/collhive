/**
 * A `stream_reset` frame discards the turn's
 * streamed text, so the regenerated answer never follows the partial one,
 * and records which model regenerates it (`Turn.regenerating`).
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the
 * WebSocket transport and `fetch` are faked.
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { buildHydratedTurns, useChatEngine } from "./useChatEngine";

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

async function bootAndSend() {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId: "conv-1" }), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  await act(async () => {
    ws.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  await act(async () => {
    result.current.setInputText("what items do I have?");
  });
  await act(async () => {
    result.current.handleSend();
  });
  const sent = ws.sentFrames.filter((f) => "message" in f);
  const turnId = sent[sent.length - 1].client_turn_id as string;
  return { result, ws, turnId };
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

const PARTIAL = "Here's a summary of your items: you hold five items, all in one list — Gam";
const REGENERATED = "Here's an overview of your items: Alpha, Beta, Gamma.";

describe("useChatEngine — stream_reset", () => {
  it("discards the streamed text and records the regenerating model", async () => {
    const { result, ws, turnId } = await bootAndSend();
    expect(turnId).toBeTruthy();

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: PARTIAL });
    });
    expect(result.current.turns[0].responseText).toBe(PARTIAL);
    expect(result.current.turns[0].regenerating).toBeUndefined();

    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: turnId,
        reason: "connection_dropped",
        model: "backup",
      });
    });
    expect(result.current.turns[0].responseText).toBe("");
    expect(result.current.turns[0].regenerating).toBe("backup");
    expect(result.current.turns[0].regenerationReason).toBe("connection_dropped");
    expect(result.current.turns[0].status).toBe("pending");

    // The regenerated answer streams into an empty bubble — never after
    // the partial one.
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: REGENERATED });
    });
    expect(result.current.turns[0].responseText).toBe(REGENERATED);

    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: turnId, content: REGENERATED });
    });
    expect(result.current.turns[0].responseText).toBe(REGENERATED);
    expect(result.current.turns[0].status).toBe("done");
  });

  it("records a same-model regeneration", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: PARTIAL });
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: turnId,
        reason: "model_error",
        model: "same",
      });
    });
    expect(result.current.turns[0].responseText).toBe("");
    expect(result.current.turns[0].regenerating).toBe("same");
    expect(result.current.turns[0].regenerationReason).toBe("model_error");
  });

  it("a consult divider's split point returns to 0 with the discarded text", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: PARTIAL });
      ws.triggerFrame({
        type: "consult",
        target_persona_id: "p-2",
        target_persona_name: "Finance",
        target_skill_id: null,
        status: "started",
        tool_calls: 0,
      });
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " and more" });
    });
    expect(result.current.turns[0].consult?.splitAt).toBe(PARTIAL.length);

    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: turnId,
        reason: "connection_dropped",
        model: "backup",
      });
    });
    expect(result.current.turns[0].responseText).toBe("");
    expect(result.current.turns[0].consult?.splitAt).toBe(0);
    expect(result.current.turns[0].consult?.personaName).toBe("Finance");
  });

  it("ignores a stale turn's reset", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: PARTIAL });
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "some-other-turn",
        reason: "connection_dropped",
        model: "backup",
      });
    });
    expect(result.current.turns[0].responseText).toBe(PARTIAL);
    expect(result.current.turns[0].regenerating).toBeUndefined();
  });
});

describe("buildHydratedTurns — a regenerated answer on reload", () => {
  const base = {
    created_at: "2026-10-06T10:00:00Z",
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
  };

  it("rebuilds the quiet note's fields from the stored llm_stream_regenerated row", () => {
    const turns = buildHydratedTurns([
      { ...base, id: "u", sequence: 1, role: "user", content: "q", trace_events: [] },
      {
        ...base,
        id: "a",
        sequence: 2,
        role: "assistant",
        content: REGENERATED,
        trace_events: [
          {
            event_type: "llm_stream_regenerated",
            sequence: 3,
            actor: "subagent",
            payload: { reason: "model_error", model: "same" },
          },
        ],
      },
    ] as never);
    expect(turns[0].regenerating).toBe("same");
    expect(turns[0].regenerationReason).toBe("model_error");
    expect(turns[0].responseText).toBe(REGENERATED);
  });

  it("leaves a turn with no regeneration alone", () => {
    const turns = buildHydratedTurns([
      { ...base, id: "u", sequence: 1, role: "user", content: "q", trace_events: [] },
      { ...base, id: "a", sequence: 2, role: "assistant", content: "a", trace_events: [] },
    ] as never);
    expect(turns[0].regenerating).toBeUndefined();
  });
});
