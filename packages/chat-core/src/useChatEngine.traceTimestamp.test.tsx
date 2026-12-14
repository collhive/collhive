/**
 * A trace row carries its own instant: a live `trace_event`
 * frame keeps its `ts`, and a reloaded conversation keeps the stored row's `ts`
 * (`TraceEventOut.ts`, which the hydration mapping used to drop).
 *
 * Sociable: the real `useChatEngine`; only the WebSocket and `fetch` are faked.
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
  static instances = 0;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
    FakeWebSocket.instances += 1;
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

  triggerClose(code = 1006) {
    this.onclose?.(new CloseEvent("close", { code, wasClean: false }));
  }

  chatFrames() {
    return this.sentFrames.filter((f) => "message" in f);
  }

  /** The frames of one type the client sent (`watch`, `unwatch`, `stop`). */
  framesOfType(type: string) {
    return this.sentFrames.filter((f) => f.type === type);
  }
}

// The consent window; a test that wants the turn to stay at its consent prompt
// hands back a promise that never settles.
let popupImpl: (url: string) => Promise<{ closed: true; success: boolean; claimHandle: string }> =
  () => Promise.resolve({ closed: true as const, success: true, claimHandle: "claim-1" });

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    // The consent window hands back a one-time claim handle.
    openOAuthPopup: (url) => popupImpl(url),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
}

function msg(over: Partial<MessageOut> & Pick<MessageOut, "sequence" | "role">): MessageOut {
  return {
    id: `m-${over.sequence}`,
    content: over.role === "user" ? `prompt ${over.sequence}` : `reply ${over.sequence}`,
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
    ...over,
  };
}

let conversationMessages: MessageOut[] = [];
// What the conversation read says about the server's turn.
let activeTurn: Record<string, unknown> | null = null;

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
        can_debug: true,
      });
    }
    const convMatch = /\/api\/conversations\/(conv-\d)/.exec(url);
    if (convMatch) {
      const body = {
        id: convMatch[1],
        created_at: "2026-10-06T10:00:00Z",
        last_message_at: "2026-10-06T10:00:00Z",
        message_count: conversationMessages.length,
        title: null,
        personas: [],
        messages: conversationMessages,
        active_turn: activeTurn,
      };
      return json(body);
    }
    if (url.includes("/api/oauth/consents/claim")) {
      return json({ mcp_server_id: "srv-1", mcp_server_display_name: "Slack" });
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  }) as typeof globalThis.fetch;
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

let openId: string | undefined;

async function bootHook(conversationId?: string, opts: { onResync?: () => void } = {}) {
  openId = conversationId;
  const { result, rerender } = renderHook(
    () => useChatEngine(vi.fn(), { conversationId: openId, ...opts }),
    { wrapper: wrapper(makeAdapter()) }
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return {
    result,
    ws: FakeWebSocket.lastInstance as FakeWebSocket,
    openConversation: async (id: string) => {
      openId = id;
      await act(async () => {
        rerender();
      });
    },
  };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  popupImpl = () =>
    Promise.resolve({ closed: true as const, success: true, claimHandle: "claim-1" });
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  FakeWebSocket.instances = 0;
  conversationMessages = [];
  activeTurn = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function bootAndSend() {
  const { result, ws } = await bootHook("conv-1");
  await act(async () => {
    result.current.setInputText("what accounts do I have?");
  });
  await act(async () => {
    result.current.handleSend();
  });
  const sent = ws.chatFrames();
  const turnId = sent[sent.length - 1].client_turn_id as string;
  return { result, ws, turnId };
}

describe("useChatEngine - a trace row's timestamp", () => {
  it("a live trace_event frame keeps its ts on the turn's trace event", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        turn_id: turnId,
        event_type: "tool_called",
        sequence: 1,
        actor: "a",
        payload: {},
        ts: "2026-11-12T14:07:32.500000Z",
      });
      ws.triggerFrame({
        type: "trace_event",
        turn_id: turnId,
        event_type: "tool_called",
        sequence: 2,
        actor: "a",
        payload: {},
      });
    });
    const events = result.current.turns[0].traceEvents;
    expect(events[0].ts).toBe("2026-11-12T14:07:32.500000Z");
    expect(events[1].ts).toBeUndefined();
  });

  it("a reloaded conversation carries the stored row's ts onto the frame", async () => {
    const { result } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns([
        msg({ sequence: 1, role: "user" }),
        msg({
          sequence: 2,
          role: "assistant",
          trace_events: [
            {
              event_type: "tool_called",
              sequence: 1,
              actor: "a",
              payload: null,
              ts: "2026-11-12T14:07:32.500000Z",
            },
          ],
        }),
      ]);
    });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0].traceEvents[0].ts).toBe("2026-11-12T14:07:32.500000Z");
  });
});
