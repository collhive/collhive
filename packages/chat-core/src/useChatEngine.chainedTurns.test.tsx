/**
 * A turn answered by several personas in turn, in the headless engine: each persona's
 * step is its own bubble under the one prompt, opened by the `chain_step` frame under the
 * turn id the server gave the step, with the "Choosing the next persona…" progress; the
 * reload shows the same bubbles, and tells a chained step from a retry by its step.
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
import { describeProgress } from "./describeProgress";
import { buildHydratedTurns, useChatEngine } from "./useChatEngine";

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

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    // The consent window hands back a one-time claim handle.
    openOAuthPopup: (_url) =>
      Promise.resolve({ closed: true as const, success: true, claimHandle: "claim-1" }),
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
let conversationFetches = 0;
// When set, the conversation GET waits for this promise (a slow re-read).
let conversationGate: Promise<void> | null = null;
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
    if (url.includes("/api/conversations/conv-1")) {
      conversationFetches += 1;
      const body = {
        id: "conv-1",
        created_at: "2026-10-06T10:00:00Z",
        last_message_at: "2026-10-06T10:00:00Z",
        message_count: conversationMessages.length,
        title: null,
        personas: [],
        messages: conversationMessages,
        active_turn: activeTurn,
      };
      return conversationGate ? conversationGate.then(() => json(body)) : json(body);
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

async function bootHook(conversationId?: string, opts: { onResync?: () => void } = {}) {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId, ...opts }), {
    wrapper: wrapper(makeAdapter()),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, ws: FakeWebSocket.lastInstance as FakeWebSocket };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  FakeWebSocket.instances = 0;
  conversationMessages = [];
  conversationFetches = 0;
  conversationGate = null;
  activeTurn = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const routedRow = (name: string) => ({
  event_type: "group_routed",
  sequence: 1,
  actor: "supervisor",
  ts: "2026-10-06T10:00:00Z",
  payload: { persona_id: `p-${name}`, persona_name: name, reason: "routed" },
});

describe("a chained turn, reloaded", () => {
  it("shows each persona's answer as its own bubble, the later ones without a second prompt", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", content: "from A", trace_events: [routedRow("A")] }),
      msg({
        sequence: 3,
        role: "assistant",
        content: "from B",
        chain_step: 1,
        trace_events: [routedRow("B")],
      }),
    ]);
    expect(turns.map((t) => [t.persona?.name, t.responseText, t.isRetry ?? false])).toEqual([
      ["A", "from A", false],
      ["B", "from B", false],
    ]);
    expect(turns[0].chainStep).toBeUndefined();
    expect(turns[1]).toMatchObject({ chainStep: 1, userMessageId: "msg-1", id: "history-3" });
  });

  it("still reads a repeat of the same step as a retry, and a chained step after it as a step", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", content: "from A", trace_events: [routedRow("A")] }),
      msg({ sequence: 3, role: "assistant", is_error: true, content: "busy", chain_step: 1 }),
      msg({ sequence: 4, role: "assistant", content: "from B", chain_step: 1 }),
      msg({ sequence: 5, role: "assistant", content: "from C", chain_step: 2 }),
    ]);
    expect(turns.map((t) => (t.isRetry ? "retry" : (t.chainStep ?? 0)))).toEqual([
      0,
      1,
      "retry",
      2,
    ]);
  });

  it("reads a retry of the first answer as a retry even with a chained step later", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", is_error: true, content: "busy" }),
      msg({ sequence: 3, role: "assistant", content: "from A" }),
      msg({ sequence: 4, role: "assistant", content: "from B", chain_step: 1 }),
    ]);
    expect(turns.map((t) => (t.isRetry ? "retry" : (t.chainStep ?? 0)))).toEqual([0, "retry", 1]);
  });

  it("draws no bubble for a step the router ended after a Retry", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", content: "from A" }),
      msg({ sequence: 3, role: "assistant", is_error: true, content: "busy", chain_step: 1 }),
      msg({ sequence: 4, role: "assistant", content: "", chain_step: 1 }),
    ]);
    expect(turns.map((t) => [t.chainStep ?? 0, t.status])).toEqual([
      [0, "done"],
      [1, "error"],
    ]);
  });

  it("a plain turn with no chained step hydrates exactly as before", () => {
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({ sequence: 2, role: "assistant" }),
    ]);
    expect(turn.chainStep).toBeUndefined();
    expect(turn.isRetry).toBe(false);
  });

  it("a step still running on the server is a new bubble, not a retry attempt", () => {
    const turns = buildHydratedTurns(
      [
        msg({ sequence: 1, role: "user", id: "msg-1" }),
        msg({ sequence: 2, role: "assistant", content: "from A" }),
      ],
      Date.now(),
      { status: "running", turn_id: "srv-step-1", user_message_id: "msg-1", chain_step: 1 } as never
    );
    expect(turns).toHaveLength(2);
    expect(turns[1]).toMatchObject({ status: "pending", chainStep: 1, attached: true });
    expect(turns[1].isRetry).toBeFalsy();
  });

  it("an attempt still reported running on the step of the answer just stored is not a bubble of its own", () => {
    // The server keeps a turn running until its process has stored the attempt's end, a moment
    // after the answer is stored; a read in that moment (a reload right after the answer) must
    // show the answer once. Drawn live, the runner's text snapshot filled it a second time.
    const messages = [
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", is_error: true, content: "busy" }),
      msg({ sequence: 3, role: "assistant", content: "the answer", is_error: false }),
    ];
    const finishing = {
      status: "running",
      turn_id: "srv-turn",
      user_message_id: "msg-1",
      chain_step: 0,
    } as never;
    const turns = buildHydratedTurns(messages, Date.now(), finishing);
    expect(turns.map((t) => [t.responseText, t.status, t.attached ?? false])).toEqual([
      ["", "error", false],
      ["the answer", "done", false],
    ]);
    // The same for the second persona's answer of a chained turn.
    const chained = buildHydratedTurns(
      [
        msg({ sequence: 1, role: "user", id: "msg-1" }),
        msg({ sequence: 2, role: "assistant", content: "from A" }),
        msg({ sequence: 3, role: "assistant", content: "from B", chain_step: 1 }),
      ],
      Date.now(),
      { status: "running", turn_id: "srv-turn", user_message_id: "msg-1", chain_step: 1 } as never
    );
    expect(chained).toHaveLength(2);
    expect(chained.some((t) => t.attached)).toBe(false);
  });

  it("a chained step paused after the first answer is drawn with its card and Stop, however its step is reported", () => {
    const turns = buildHydratedTurns(
      [
        msg({ sequence: 1, role: "user", id: "msg-1" }),
        msg({ sequence: 2, role: "assistant", content: "from A" }),
      ],
      Date.now(),
      {
        status: "paused",
        wait_reason: "tool_limit",
        turn_id: "srv-step-1",
        user_message_id: "msg-1",
        chain_step: 0,
        question: { request_id: "claim-1", calls_made: 5, soft_limit: 5, hard_limit: 12 },
      } as never
    );
    expect(turns).toHaveLength(2);
    expect(turns[1]).toMatchObject({
      status: "pending",
      attached: true,
      pausedFor: "tool_limit",
      chainStep: 1,
      toolLimitPrompt: { requestId: "claim-1", callsMade: 5 },
    });
  });

  it("a retry attempt running after an error reply stays a retry", () => {
    const turns = buildHydratedTurns(
      [
        msg({ sequence: 1, role: "user", id: "msg-1" }),
        msg({ sequence: 2, role: "assistant", is_error: true, content: "busy", chain_step: 1 }),
      ],
      Date.now(),
      { status: "running", turn_id: "srv-retry", user_message_id: "msg-1" } as never
    );
    expect(turns[turns.length - 1]).toMatchObject({ status: "pending", isRetry: true });
  });
});

describe("a chained turn, live", () => {
  it("opens a bubble per step, with the routing line, and ends one the router left empty", async () => {
    const { result, ws } = await bootHook();
    await act(async () => {
      result.current.setInputText("plan it");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const first = result.current.turns[0].id;
    await act(async () => {
      ws.triggerFrame({ type: "routed", turn_id: first, persona_id: "pa", persona_name: "A" });
      ws.triggerFrame({ type: "text_chunk", turn_id: first, content: "from A", offset: 0 });
      ws.triggerFrame({
        type: "response",
        turn_id: first,
        content: "from A",
        message_id: "msg-2",
        user_message_id: "msg-1",
      });
      ws.triggerFrame({ type: "chain_step", turn_id: "step-1", step: 1, user_message_id: "msg-1" });
    });
    expect(result.current.turns.map((t) => [t.id, t.status, t.chainStep])).toEqual([
      [first, "done", undefined],
      ["step-1", "pending", 1],
    ]);
    expect(describeProgress(result.current.turns[1].progress, "CollHive")).toBe(
      "Choosing the next persona…"
    );
    expect(result.current.turns[1].userMessageId).toBe("msg-1");
    expect(result.current.turns[1].userText).toBe("plan it");

    await act(async () => {
      ws.triggerFrame({ type: "routed", turn_id: "step-1", persona_id: "pb", persona_name: "B" });
      ws.triggerFrame({ type: "text_chunk", turn_id: "step-1", content: "from B", offset: 0 });
      ws.triggerFrame({
        type: "response",
        turn_id: "step-1",
        content: "from B",
        message_id: "msg-3",
        user_message_id: "msg-1",
      });
    });
    const [a, b] = result.current.turns;
    expect([a.persona?.name, a.responseText]).toEqual(["A", "from A"]);
    expect([b.persona?.name, b.responseText, b.status]).toEqual(["B", "from B", "done"]);

    // A third step the router leaves empty: its bubble goes away, the two answers stay.
    await act(async () => {
      ws.triggerFrame({ type: "chain_step", turn_id: "step-2", step: 2, user_message_id: "msg-1" });
    });
    expect(result.current.turns).toHaveLength(3);
    await act(async () => {
      ws.triggerFrame({ type: "chain_done", turn_id: "step-2" });
    });
    expect(result.current.turns.map((t) => t.id)).toEqual([first, "step-1"]);
    expect(result.current.canStop).toBe(false);
  });
});

describe("an attempt reported running that is not drawn", () => {
  it("reads the conversation again on the turn's closing idle, and shows the next step then", async () => {
    // A reload reads the answer of step 0 with an attempt still reported on step 0: it is
    // finishing, not drawn. The step that follows is only on the server by the time it ends.
    const first = [
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({ sequence: 2, role: "assistant", content: "from A" }),
    ];
    conversationMessages = first;
    activeTurn = { status: "running", turn_id: "srv", user_message_id: "msg-1", chain_step: 0 };
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(first, activeTurn as never);
    });
    expect(result.current.turns.map((t) => [t.responseText, t.attached ?? false])).toEqual([
      ["from A", false],
    ]);
    const before = conversationFetches;

    // The server stores the next step's answer and ends the turn.
    conversationMessages = [
      ...first,
      msg({ sequence: 3, role: "assistant", content: "from B", chain_step: 1 }),
    ];
    activeTurn = null;
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "idle",
        turn_id: "srv",
      });
    });
    await waitFor(() =>
      expect(result.current.turns.map((t) => t.responseText)).toEqual(["from A", "from B"])
    );
    expect(conversationFetches).toBe(before + 1);

    // Nothing is remembered any more: a second idle reads nothing.
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "idle",
        turn_id: "srv",
      });
    });
    expect(conversationFetches).toBe(before + 1);
  });
});
