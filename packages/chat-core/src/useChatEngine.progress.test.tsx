/**
 * The `progress` frame puts "what the turn is doing" on the turn
 * (`Turn.progress`), for the compact bubble's running line. Live frames set it,
 * answer text, `stream_reset` and the turn's end clear it, and a `turn_state`
 * frame (a reload, a second tab) restores it.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the WebSocket
 * transport and `fetch` are faked.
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

const promptOnly = (): MessageOut[] => [msg({ sequence: 1, role: "user", id: "msg-1" })];

const RUNNING = {
  status: "running",
  wait_reason: null,
  turn_id: "srv-turn-1",
  user_message_id: "msg-1",
};

function turnState(text: string) {
  return {
    type: "turn_state",
    conversation_id: "conv-1",
    status: "running",
    wait_reason: null,
    turn_id: "srv-turn-1",
    user_message_id: "msg-1",
    text,
  };
}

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

function progress(turnId: string, kind: string, extra: Record<string, unknown> = {}) {
  return { type: "progress", turn_id: turnId, kind, ...extra };
}

describe("useChatEngine - progress frames", () => {
  it("each frame replaces the turn's progress", async () => {
    const { result, ws, turnId } = await bootAndSend();
    expect(result.current.turns[0].progress).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(progress(turnId, "thinking"));
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "thinking" });
    await act(async () => {
      ws.triggerFrame(progress(turnId, "using_tool", { server_name: "Gmail" }));
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "using_tool", serverName: "Gmail" });
    await act(async () => {
      ws.triggerFrame(progress(turnId, "consulting", { persona_name: "Finance" }));
    });
    expect(result.current.turns[0].progress).toEqual({
      kind: "consulting",
      personaName: "Finance",
    });
  });

  it("ignores a frame for another turn and a kind it does not know", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(progress(turnId, "thinking"));
      ws.triggerFrame(progress("some-other-turn", "using_tool", { server_name: "Gmail" }));
      ws.triggerFrame(progress(turnId, "dancing"));
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "thinking" });
  });

  it("answer text clears it", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(progress(turnId, "reading_results"));
    });
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: "Hi", offset: 0 });
    });
    expect(result.current.turns[0].progress).toBeUndefined();
    expect(result.current.turns[0].responseText).toBe("Hi");
  });

  it("a stream_reset clears it", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(progress(turnId, "reading_results"));
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: turnId,
        reason: "model_error",
        model: "same",
      });
    });
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("the end of the turn clears it: a response, and an error", async () => {
    const first = await bootAndSend();
    await act(async () => {
      first.ws.triggerFrame(progress(first.turnId, "thinking"));
    });
    await act(async () => {
      first.ws.triggerFrame({ type: "response", turn_id: first.turnId, content: "Done" });
    });
    expect(first.result.current.turns[0]).toMatchObject({ status: "done" });
    expect(first.result.current.turns[0].progress).toBeUndefined();

    const second = await bootAndSend();
    await act(async () => {
      second.ws.triggerFrame(progress(second.turnId, "using_tool", { server_name: "Gmail" }));
    });
    await act(async () => {
      second.ws.triggerFrame({
        type: "error",
        turn_id: second.turnId,
        code: "internal_error",
        detail: "boom",
      });
    });
    expect(second.result.current.turns[0]).toMatchObject({ status: "error" });
    expect(second.result.current.turns[0].progress).toBeUndefined();
  });

  it("a reload restores it from the turn_state frame", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({
        ...turnState(""),
        progress: { kind: "using_tool", server_name: "Gmail" },
      });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toEqual({ kind: "using_tool", serverName: "Gmail" });
    // ... and the next frame moves it on.
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "reading_results"));
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "reading_results" });
  });

  it("a progress frame that arrives before the conversation is read is kept for the turn", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "consulting", { persona_name: "Finance" }));
    });
    await act(async () => {
      ws.triggerFrame(turnState(""));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toEqual({
      kind: "consulting",
      personaName: "Finance",
    });
  });

  it("a state with text has no progress, and a state without one wipes none", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({
        ...turnState("Hello"),
        progress: { kind: "using_tool", server_name: "Gmail" },
      });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].responseText).toBe("Hello");
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("a state frame with no progress leaves the one a frame set", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), progress: { kind: "thinking" } });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "using_tool", { server_name: "Gmail" }));
    });
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), progress: null });
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "using_tool", serverName: "Gmail" });
  });

  // --- the clears and guards of the reattach path --------------------------------------

  it("needs_consent and needs_credential end the line", async () => {
    popupImpl = () => new Promise(() => {});
    const first = await bootAndSend();
    await act(async () => {
      first.ws.triggerFrame(progress(first.turnId, "using_tool", { server_name: "Gmail" }));
    });
    await act(async () => {
      first.ws.triggerFrame({
        type: "needs_consent",
        turn_id: first.turnId,
        mcp_server_id: "srv-1",
        mcp_server_name: "Gmail",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
      });
    });
    await waitFor(() => expect(first.result.current.turns[0].status).toBe("needs_consent"));
    expect(first.result.current.turns[0].progress).toBeUndefined();

    const second = await bootAndSend();
    await act(async () => {
      second.ws.triggerFrame(progress(second.turnId, "using_tool", { server_name: "Gmail" }));
    });
    await act(async () => {
      second.ws.triggerFrame({
        type: "needs_credential",
        turn_id: second.turnId,
        mcp_server_id: "srv-2",
        mcp_server_name: "Acme API",
        credential_scheme: "bearer",
      });
    });
    expect(second.result.current.turns[0].status).toBe("needs_credential");
    expect(second.result.current.turns[0].progress).toBeUndefined();
  });

  it("a state frame moves the line of a turn already followed", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), progress: { kind: "thinking" } });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    await act(async () => {
      ws.triggerFrame({
        ...turnState(""),
        progress: { kind: "consulting", persona_name: "Finance" },
      });
    });
    expect(result.current.turns[0].progress).toEqual({
      kind: "consulting",
      personaName: "Finance",
    });
  });

  it("a state frame of another conversation never lands on this turn", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), progress: { kind: "thinking" } });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    await act(async () => {
      ws.triggerFrame({
        ...turnState(""),
        conversation_id: "conv-2",
        progress: { kind: "using_tool", server_name: "Gmail" },
      });
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "thinking" });
  });

  it("a line kept for one conversation never lands on the turn of the one opened next", async () => {
    conversationMessages = [];
    const { result, ws, openConversation } = await bootHook("conv-1");
    // Nothing is followed in conv-1: the frame is kept for a turn that may come.
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "using_tool", { server_name: "Gmail" }));
    });
    // The user opens conv-2, whose turn has the same id and no line yet.
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    await openConversation("conv-2");
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), conversation_id: "conv-2" });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("a line kept before an idle state is gone when a turn runs later", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "using_tool", { server_name: "Gmail" }));
    });
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), status: "idle" });
    });
    activeTurn = RUNNING;
    await act(async () => {
      ws.triggerFrame(turnState(""));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("a line kept for another turn id is not put on the followed turn", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(progress("some-other-turn", "thinking"));
    });
    await act(async () => {
      ws.triggerFrame(turnState(""));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("a kept line gives way to text the followed turn already has", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "reading_results"));
    });
    await act(async () => {
      ws.triggerFrame(turnState("Hello"));
    });
    await waitFor(() => expect(result.current.turns[0]?.responseText).toBe("Hello"));
    expect(result.current.turns[0].progress).toBeUndefined();
  });

  it("a second read of the same running turn keeps its line", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({ ...turnState(""), progress: { kind: "thinking" } });
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    expect(result.current.turns[0].progress).toEqual({ kind: "thinking" });
  });

  it("a stream_reset before the conversation is read drops the line kept before it", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(progress("srv-turn-1", "reading_results"));
    });
    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "srv-turn-1",
        reason: "resumed",
        model: "same",
      });
    });
    await act(async () => {
      ws.triggerFrame(turnState(""));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].progress).toBeUndefined();
  });
});
