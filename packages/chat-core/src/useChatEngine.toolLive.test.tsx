/**
 * `tool_live` frames put a running call's live view on the turn: the frame adds it (a repeat
 * for the same call replaces it), its call's trace row removes it, the turn's end removes
 * every one, a frame naming another turn is ignored, and nothing is ever stored.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the WebSocket transport and
 * `fetch` are faked.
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
    result.current.setInputText("what accounts do I have?");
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

function live(turnId: string, callId: string, extra = {}) {
  return {
    type: "tool_live",
    turn_id: turnId,
    call_id: callId,
    tool: "browse",
    server_id: "svc-1",
    server_kind: "service",
    max_fps: 10,
    kinds: ["frame", "text"],
    handle: `handle-${callId}`,
    ...extra,
  };
}

const entry = (callId: string) => ({
  callId,
  tool: "browse",
  serverId: "svc-1",
  serverKind: "service",
  maxFps: 10,
  kinds: ["frame", "text"],
  handle: `handle-${callId}`,
});

describe("useChatEngine — tool_live", () => {
  it("attaches the call's live view to the turn, one entry per call", async () => {
    const { result, ws, turnId } = await bootAndSend();
    expect(result.current.turns[0].liveViews).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(live(turnId, "a"));
      ws.triggerFrame(live(turnId, "b"));
      ws.triggerFrame(live(turnId, "a", { handle: "handle-a" }));
    });
    expect(result.current.turns[0].liveViews).toEqual([entry("a"), entry("b")]);
  });

  it("drops a call's view when its trace row arrives, and only that call's", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(live(turnId, "a"));
      ws.triggerFrame(live(turnId, "b"));
    });
    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        turn_id: turnId,
        event_type: "service_call",
        sequence: 3,
        actor: "agent",
        payload: { call_id: "a", outcome: "ok" },
      });
    });
    // Ending, not gone: the view finishes (its final line is heard) and drops itself.
    expect(result.current.turns[0].liveViews).toEqual([
      { ...entry("a"), ending: true },
      entry("b"),
    ]);
    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        turn_id: turnId,
        event_type: "environment_live_view",
        sequence: 4,
        actor: "agent",
        payload: { call_id: "b" },
      });
    });
    expect(result.current.turns[0].liveViews?.map((v) => v.ending)).toEqual([true, true]);
  });

  it("marks the views as ending when a tool returns (the always-sent reading_results progress)", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(live(turnId, "a"));
    });
    await act(async () => {
      ws.triggerFrame({ type: "progress", turn_id: turnId, kind: "using_tool", server_name: "S" });
    });
    expect(result.current.turns[0].liveViews).toHaveLength(1); // still running
    await act(async () => {
      ws.triggerFrame({ type: "progress", turn_id: turnId, kind: "reading_results" });
    });
    expect(result.current.turns[0].liveViews).toEqual([{ ...entry("a"), ending: true }]);
    expect(result.current.turns[0].progress?.kind).toBe("reading_results");
  });

  it("ignores a frame naming another turn or carrying no handle", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(live("some-other-turn", "a"));
      ws.triggerFrame(live(turnId, "b", { handle: "" }));
    });
    expect(result.current.turns[0].liveViews).toBeUndefined();
  });

  it("clears at turn end, on a response and on an error", async () => {
    const first = await bootAndSend();
    await act(async () => {
      first.ws.triggerFrame(live(first.turnId, "a"));
    });
    await act(async () => {
      first.ws.triggerFrame({ type: "response", turn_id: first.turnId, content: "done" });
    });
    expect(first.result.current.turns[0].status).toBe("done");
    expect(first.result.current.turns[0].liveViews).toBeUndefined();

    const second = await bootAndSend();
    await act(async () => {
      second.ws.triggerFrame(live(second.turnId, "a"));
    });
    await act(async () => {
      second.ws.triggerFrame({ type: "error", turn_id: second.turnId, detail: "boom" });
    });
    expect(second.result.current.turns[0].status).toBe("error");
    expect(second.result.current.turns[0].liveViews).toBeUndefined();
  });

  it("is never stored: a reopened conversation has no live view", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(live(turnId, "a"));
    });
    expect(result.current.turns[0].liveViews).toHaveLength(1);
    const fresh = renderHook(() => useChatEngine(vi.fn(), { conversationId: "conv-1" }), {
      wrapper: wrapper(makeAdapter()),
    });
    await waitFor(() => expect(fresh.result.current.turns).toEqual([]));
    expect(JSON.stringify(fresh.result.current.turns)).not.toContain("handle-a");
  });
});
