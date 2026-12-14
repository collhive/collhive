/**
 * ↻ Retry, the recovery line, reloads and reconnects,
 * in the headless engine.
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
import { canOfferRetry } from "./retry";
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

async function bootHook(conversationId?: string) {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId }), {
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
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function sendAndFail(
  result: Awaited<ReturnType<typeof bootHook>>["result"],
  ws: FakeWebSocket,
  error: Record<string, unknown>
) {
  await act(async () => {
    result.current.setInputText("bill the client");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await act(async () => {
    ws.triggerFrame({ type: "error", code: "llm_transient", detail: "Model down.", ...error });
  });
}

describe("useChatEngine — ↻ Retry", () => {
  it("keeps the error frame's retry fields on the turn", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, {
      retryable: true,
      user_message_id: "msg-1",
      wrote_tools: ["create_order (Inventory)"],
    });
    const turn = result.current.turns[0];
    expect(turn.status).toBe("error");
    expect(turn.userMessageId).toBe("msg-1");
    expect(turn.retryable).toBe(true);
    expect(turn.wroteTools).toEqual(["create_order (Inventory)"]);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("a frame with no `retryable` (the router's bare crash frame) is not retryable", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { code: "internal_error", user_message_id: "msg-1" });
    expect(result.current.turns[0].retryable).toBe(false);
    expect(canOfferRetry(result.current.turns[0])).toBe(false);
  });

  it("retryTurn sends retry_of, the turn's skill and the debug request, under the same prompt", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInvokedSkill({
        id: "skill-7",
        displayName: "Billing",
        personaName: "Finance",
      });
      result.current.setDebugView(true);
    });
    await sendAndFail(result, ws, { retryable: true, user_message_id: "msg-1" });
    const failedId = result.current.turns[0].id;

    await act(async () => {
      result.current.retryTurn(failedId);
    });

    const frames = ws.chatFrames();
    expect(frames).toHaveLength(2);
    expect(frames[1]).toMatchObject({
      message: "bill the client",
      conversation_id: "conv-1",
      retry_of: "msg-1",
      skill_id: "skill-7",
      debug: true,
    });
    expect(frames[1].attachments).toBeUndefined();
    // The failed turn stays as the record; the attempt is a new pending
    // turn under the same prompt.
    expect(result.current.turns.map((t) => [t.status, t.isRetry ?? false])).toEqual([
      ["error", false],
      ["pending", true],
    ]);
    expect(frames[1].client_turn_id).toBe(result.current.turns[1].id);
  });

  it("retryTurn does nothing while a turn is pending", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { retryable: true, user_message_id: "msg-1" });
    const failedId = result.current.turns[0].id;
    await act(async () => {
      result.current.setInputText("another question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(result.current.pending).toBe(true);

    await act(async () => {
      result.current.retryTurn(failedId);
    });
    expect(ws.chatFrames()).toHaveLength(2);
    expect(ws.chatFrames().some((f) => "retry_of" in f)).toBe(false);
  });

  it("the paused-with-writes turn can be retried with its pause frame's id", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("bill them, then post to Slack");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Slack",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "s",
        user_message_id: "msg-9",
        retryable: true,
        wrote_tools: ["create_order (Inventory)"],
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("consent_declined"));
    const paused = result.current.turns[0];
    expect(paused.wroteTools).toEqual(["create_order (Inventory)"]);
    expect(canOfferRetry(paused)).toBe(true);

    await act(async () => {
      result.current.retryTurn(paused.id);
    });
    const frames = ws.chatFrames();
    expect(frames).toHaveLength(2);
    expect(frames[1].retry_of).toBe("msg-9");
  });

  it("shows the model's recovery with Detailed view off", async () => {
    const { result, ws } = await bootHook("conv-1");
    expect(result.current.detailedView).toBe(false);
    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({ type: "recovery", event_type: "llm_retrying", model_name: "gpt-x" });
    });
    expect(result.current.turns[0].recovery).toBe("retrying");
    await act(async () => {
      ws.triggerFrame({
        type: "recovery",
        event_type: "llm_fallback",
        from_model: "gpt-x",
        to_model: "backup",
      });
    });
    expect(result.current.turns[0].recovery).toBe("fallback");
    // No trace rows were added: the line is not Detailed view's trace.
    expect(result.current.turns[0].traceEvents).toEqual([]);
    // No `model_name` on the frame (the server withheld it): no name kept.
    expect(result.current.turns[0].recoveryModel).toBeUndefined();
  });

  it("keeps the backup's name when the server sends it", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "recovery",
        event_type: "llm_fallback",
        model_name: "Mistral Large",
      });
    });
    expect(result.current.turns[0].recovery).toBe("fallback");
    expect(result.current.turns[0].recoveryModel).toBe("Mistral Large");
    // The backup's own retry keeps the name; a later hop names its backup.
    await act(async () => {
      ws.triggerFrame({ type: "recovery", event_type: "llm_retrying" });
    });
    expect(result.current.turns[0].recoveryModel).toBe("Mistral Large");
    await act(async () => {
      ws.triggerFrame({ type: "recovery", event_type: "llm_fallback", model_name: "Llama 3.3" });
    });
    expect(result.current.turns[0].recoveryModel).toBe("Llama 3.3");
  });

  it("re-reads the open conversation after a reconnect, keeping the server's Retry and write warning", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("long question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(result.current.pending).toBe(true);
    // The server stored the prompt; the turn was dropped with no reply.
    // The server, deciding: the dropped turn wrote before it was cut.
    conversationMessages = [
      msg({
        sequence: 1,
        role: "user",
        content: "long question",
        retry: { allowed: true, running: false, wrote_tools: ["create_order (Inventory)"] },
      }),
    ];

    vi.useFakeTimers({ shouldAdvanceTime: true });
    await act(async () => {
      ws.triggerClose(1006);
    });
    await act(async () => {
      vi.advanceTimersByTime(1100);
    });
    await waitFor(() => expect(FakeWebSocket.instances).toBe(2));
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => expect(conversationFetches).toBe(1));
    await waitFor(() => expect(result.current.turns[0].status).toBe("error"));
    const turn = result.current.turns[0];
    expect(result.current.turns).toHaveLength(1);
    expect(turn.userMessageId).toBe("m-1");
    expect(canOfferRetry(turn)).toBe(true);
    // The write warning survives the refetch: it is the server's.
    expect(turn.wroteTools).toEqual(["create_order (Inventory)"]);
    expect(result.current.pending).toBe(false);
  });
});

describe("buildHydratedTurns — grouping and Retry on reload", () => {
  it("groups a retried answer under its original prompt", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", content: "bill them" }),
      msg({ sequence: 2, role: "assistant", content: "Model down.", is_error: true }),
      msg({ sequence: 3, role: "assistant", content: "Invoice created." }),
    ]);
    expect(
      turns.map((t) => [t.userText, t.isRetry, t.status, t.responseText || t.errorDetail])
    ).toEqual([
      ["bill them", false, "error", "Model down."],
      ["bill them", true, "done", "Invoice created."],
    ]);
    // Answered: no Retry on reload.
    expect(turns.some(canOfferRetry)).toBe(false);
  });

  it("offers Retry where the server allows it, with the server's write warning", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({ sequence: 2, role: "assistant", is_error: true }),
      msg({
        sequence: 3,
        role: "user",
        retry: { allowed: true, running: false, wrote_tools: ["create_order (Inventory)"] },
      }),
      msg({ sequence: 4, role: "assistant", is_error: true }),
      msg({ sequence: 5, role: "assistant", is_error: true }),
    ]);
    expect(turns.map(canOfferRetry)).toEqual([false, false, true]);
    expect(turns[2]).toMatchObject({
      isRetry: true,
      userMessageId: "m-3",
      wroteTools: ["create_order (Inventory)"],
    });
  });

  it("keeps the server's undetermined writes as null (the generic warning)", () => {
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user", retry: { allowed: true, wrote_tools: null } }),
      msg({ sequence: 2, role: "assistant", is_error: true }),
    ]);
    expect(canOfferRetry(turn)).toBe(true);
    expect(turn.wroteTools).toBeNull();
  });

  it("offers no Retry when the server does not allow it — even after only error replies", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", retry: { allowed: false, wrote_tools: null } }),
      msg({ sequence: 2, role: "assistant", is_error: true }),
    ]);
    expect(turns.map(canOfferRetry)).toEqual([false]);
    // No retry info at all (an older server): no Retry either.
    const older = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({ sequence: 2, role: "assistant", is_error: true }),
    ]);
    expect(older.map(canOfferRetry)).toEqual([false]);
  });

  it("a prompt with no reply the server allows reads as unanswered, with Retry", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({ sequence: 2, role: "assistant" }),
      msg({ sequence: 3, role: "user", retry: { allowed: true, wrote_tools: [] } }),
    ]);
    expect(turns[1]).toMatchObject({ status: "error", retryable: true, userMessageId: "m-3" });
    expect(turns.map(canOfferRetry)).toEqual([false, true]);
  });

  it("a prompt that may still be running elsewhere shows neither Retry nor 'no answer'", () => {
    const [turn] = buildHydratedTurns([
      msg({
        sequence: 1,
        role: "user",
        retry: { allowed: false, running: true, wrote_tools: null },
      }),
    ]);
    expect(turn).toMatchObject({ status: "done", stillRunning: true });
    expect(turn.errorDetail).toBeNull();
    expect(canOfferRetry(turn)).toBe(false);
  });

  it("keeps an automation run's messages one turn each", () => {
    const turns = buildHydratedTurns([
      msg({ sequence: 1, role: "user", automation_run_id: "run-1" }),
      msg({ sequence: 2, role: "assistant", automation_run_id: "run-1" }),
      msg({ sequence: 3, role: "assistant", automation_run_id: "run-2" }),
    ]);
    expect(turns.map((t) => [t.userText, t.isRetry])).toEqual([
      ["prompt 1", false],
      ["", false],
    ]);
  });

  it("rebuilds the recovery note and the invoked skill from the stored trace", () => {
    const trace = (event_type: string, sequence: number, payload: Record<string, unknown>) => ({
      event_type,
      sequence,
      actor: "subagent",
      payload,
      created_at: "2026-10-06T10:00:00Z",
    });
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({
        sequence: 2,
        role: "assistant",
        trace_events: [
          trace("group_routed", 0, {
            persona_id: "p",
            persona_name: "Finance",
            reason: "skill_invoked",
            skill_id: "skill-7",
          }),
          trace("llm_retrying", 1, { model_name: "gpt-x" }),
        ] as unknown as MessageOut["trace_events"],
      }),
    ]);
    expect(turn.recovery).toBe("retrying");
    expect(turn.skillId).toBe("skill-7");
    expect(turn.recoveryModel).toBeUndefined();
  });

  it("rebuilds the backup's name from the stored llm_fallback row", () => {
    const trace = (event_type: string, sequence: number, payload: Record<string, unknown>) => ({
      event_type,
      sequence,
      actor: "subagent",
      payload,
      created_at: "2026-10-06T10:00:00Z",
    });
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({
        sequence: 2,
        role: "assistant",
        trace_events: [
          trace("llm_fallback", 0, {
            from_model: "gpt-x",
            to_model: "mistral-large-2411",
            to_model_display_name: "Mistral Large",
          }),
          trace("llm_fallback", 1, { from_model: "mistral-large-2411", to_model: "llama-eu" }),
        ] as unknown as MessageOut["trace_events"],
      }),
    ]);
    expect(turn.recovery).toBe("fallback");
    // The last hop; a row written before the display name falls back to `to_model`.
    expect(turn.recoveryModel).toBe("llama-eu");
  });
});

describe("useChatEngine — retry edge cases", () => {
  it("a reloaded prompt's Retry re-sends the server's invoked skill", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns([
        msg({
          sequence: 1,
          role: "user",
          content: "/import-statement please",
          retry: { allowed: true, wrote_tools: [], skill_id: "skill-import" },
        }),
      ]);
    });
    const turn = result.current.turns[0];
    expect(turn.skillId).toBe("skill-import");

    await act(async () => {
      result.current.retryTurn(turn.id);
    });
    const frames = ws.chatFrames();
    expect(frames[0]).toMatchObject({ retry_of: "m-1", skill_id: "skill-import" });
  });

  it("a reconnect re-read never wipes a turn sent while it was in flight", async () => {
    const { result } = await bootHook("conv-1");
    conversationMessages = [
      msg({ sequence: 1, role: "user", content: "old question" }),
      msg({ sequence: 2, role: "assistant", content: "old answer" }),
    ];
    let release: () => void = () => {};
    conversationGate = new Promise<void>((r) => {
      release = r;
    });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerClose(1006);
    });
    await act(async () => {
      vi.advanceTimersByTime(1100);
    });
    await waitFor(() => expect(FakeWebSocket.instances).toBe(2));
    const ws2 = FakeWebSocket.lastInstance as FakeWebSocket;
    await act(async () => {
      ws2.triggerOpen();
    });
    await waitFor(() => expect(conversationFetches).toBe(1));

    // The employee sends right away; the slow re-read has not resolved.
    await act(async () => {
      result.current.setInputText("new question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const newTurnId = result.current.turns[result.current.turns.length - 1].id;

    await act(async () => {
      release();
      await conversationGate;
    });
    await act(async () => {
      ws2.triggerFrame({ type: "response", content: "new answer", turn_id: newTurnId });
    });

    const last = result.current.turns[result.current.turns.length - 1];
    expect(last.id).toBe(newTurnId);
    expect(last).toMatchObject({ userText: "new question", status: "done" });
    expect(last.responseText).toBe("new answer");
    expect(result.current.turns.some((t) => t.responseText === "old answer")).toBe(false);
  });
});

describe("useChatEngine — beginHydrate (')", () => {
  it("hydrates when nothing was sent since it began, and drops the messages after a send", async () => {
    const { result } = await bootHook("conv-1");
    const stored = [msg({ sequence: 1, role: "user" }), msg({ sequence: 2, role: "assistant" })];

    let hydrate = result.current.beginHydrate();
    let applied = false;
    await act(async () => {
      applied = hydrate(stored);
    });
    expect(applied).toBe(true);
    expect(result.current.turns).toHaveLength(1);

    hydrate = result.current.beginHydrate();
    await act(async () => {
      result.current.setInputText("live question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      applied = hydrate(stored);
    });
    expect(applied).toBe(false);
    expect(result.current.turns.at(-1)?.userText).toBe("live question");
    expect(result.current.turns.at(-1)?.status).toBe("pending");
  });
});

describe("useChatEngine — the retry's wait, for the countdown", () => {
  async function sendOne() {
    const booted = await bootHook("conv-1");
    await act(async () => {
      booted.result.current.setInputText("hello");
    });
    await act(async () => {
      booted.result.current.handleSend();
    });
    return booted;
  }

  function retrying(ws: FakeWebSocket, frame: Record<string, unknown>, now: number) {
    const clock = vi.spyOn(Date, "now").mockReturnValue(now);
    try {
      ws.triggerFrame({ type: "recovery", event_type: "llm_retrying", ...frame });
    } finally {
      clock.mockRestore();
    }
  }

  it("keeps the attempt, the maximum and a deadline fixed at receipt", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(ws, { wait_ms: 80_000, attempt: 2, max_attempts: 3 }, 1_000_000);
    });
    expect(result.current.turns[0].retryWait).toEqual({
      attempt: 2,
      maxAttempts: 3,
      waitMs: 80_000,
      deadline: 1_080_000,
    });
  });

  it("keeps the retrying model's name only when the frame carries it", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(
        ws,
        { wait_ms: 17_000, attempt: 1, max_attempts: 3, model_name: "Claude Sonnet" },
        5_000
      );
    });
    expect(result.current.turns[0].retryWait?.modelName).toBe("Claude Sonnet");
    // A retry's name is not the backup's: the switch line stays nameless.
    expect(result.current.turns[0].recoveryModel).toBeUndefined();
  });

  it("a later frame replaces the wait", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(ws, { wait_ms: 1_000, attempt: 1, max_attempts: 3 }, 0);
    });
    await act(async () => {
      retrying(ws, { wait_ms: 4_000, attempt: 2, max_attempts: 3 }, 2_000);
    });
    expect(result.current.turns[0].retryWait).toEqual({
      attempt: 2,
      maxAttempts: 3,
      waitMs: 4_000,
      deadline: 6_000,
    });
  });

  it("streamed text ends the countdown but keeps the wait; the recovery note stays", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 1, max_attempts: 3 }, 0);
    });
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", content: "Here" });
    });
    // Kept, marked ended: the line holds still for a screen reader.
    expect(result.current.turns[0].retryWait).toEqual({
      attempt: 1,
      maxAttempts: 3,
      waitMs: 60_000,
      deadline: 60_000,
      ended: true,
    });
    expect(result.current.turns[0].recovery).toBe("retrying");
  });

  it("drops a recovery frame naming another turn", async () => {
    const { result, ws } = await sendOne();
    const ownId = result.current.turns[0].id;
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 1, max_attempts: 3, turn_id: "another-turn" }, 0);
    });
    expect(result.current.turns[0].recovery).toBeUndefined();
    expect(result.current.turns[0].retryWait).toBeUndefined();
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 1, max_attempts: 3, turn_id: ownId }, 0);
    });
    expect(result.current.turns[0].retryWait?.attempt).toBe(1);
  });

  it("a switch to a backup ends the countdown", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 3, max_attempts: 3 }, 0);
    });
    await act(async () => {
      ws.triggerFrame({ type: "recovery", event_type: "llm_fallback" });
    });
    expect(result.current.turns[0].retryWait).toBeUndefined();
  });

  it("the turn ending clears it — by an answer or an error", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 1, max_attempts: 3 }, 0);
    });
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Done." });
    });
    expect(result.current.turns[0].status).toBe("done");
    expect(result.current.turns[0].retryWait).toBeUndefined();

    await act(async () => {
      result.current.setInputText("again");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      retrying(ws, { wait_ms: 60_000, attempt: 1, max_attempts: 3 }, 0);
    });
    expect(result.current.turns[1].retryWait).toBeDefined();
    await act(async () => {
      ws.triggerFrame({ type: "error", detail: "The AI model is temporarily unavailable." });
    });
    expect(result.current.turns[1].status).toBe("error");
    expect(result.current.turns[1].retryWait).toBeUndefined();
  });

  it("a frame from an older server, with no wait, sets none", async () => {
    const { result, ws } = await sendOne();
    await act(async () => {
      ws.triggerFrame({ type: "recovery", event_type: "llm_retrying" });
    });
    expect(result.current.turns[0].recovery).toBe("retrying");
    expect(result.current.turns[0].retryWait).toBeUndefined();
  });

  it("a reloaded turn has no countdown, only the quiet note", () => {
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user" }),
      msg({
        sequence: 2,
        role: "assistant",
        trace_events: [
          {
            event_type: "llm_retrying",
            sequence: 0,
            actor: "subagent",
            payload: { model_name: "gpt-x", attempt: 1, max_attempts: 3, wait_ms: 60_000 },
            created_at: "2026-10-06T10:00:00Z",
          },
        ] as unknown as MessageOut["trace_events"],
      }),
    ]);
    expect(turn.recovery).toBe("retrying");
    expect(turn.retryWait).toBeUndefined();
  });
});
