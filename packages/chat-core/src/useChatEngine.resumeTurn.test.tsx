/**
 * Continue a failed turn from where it stopped, in the headless
 * engine: the `error` frame's `can_continue`, `resumeTurn` (the `resume_of`
 * frame, streamed into a new attempt under the same prompt), and the reload
 * (`MessageOut.retry.can_continue`).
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
import { canOfferRetry, canResumeTurn } from "./retry";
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
    ws.triggerFrame({
      type: "error",
      code: "internal_error",
      detail: "An internal error occurred",
      retryable: true,
      user_message_id: "msg-1",
      ...error,
    });
  });
}

describe("useChatEngine — Continue a failed turn", () => {
  it("keeps the error frame's can_continue on the turn, next to Retry", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { can_continue: true });
    const turn = result.current.turns[0];
    expect(turn.canResume).toBe(true);
    expect(canResumeTurn(turn)).toBe(true);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("a failure with no kept tool calls offers Retry alone", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, {});
    const turn = result.current.turns[0];
    expect(turn.canResume).toBe(false);
    expect(canResumeTurn(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("resumeTurn sends resume_of for the stored prompt, as a new attempt under it", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInvokedSkill({
        id: "skill-7",
        displayName: "Billing",
        personaName: "Finance",
      });
      result.current.setDebugView(true);
    });
    await sendAndFail(result, ws, { can_continue: true });
    const failedId = result.current.turns[0].id;

    await act(async () => {
      result.current.resumeTurn(failedId);
    });

    const frames = ws.chatFrames();
    expect(frames).toHaveLength(2);
    expect(frames[1]).toMatchObject({
      message: "",
      conversation_id: "conv-1",
      resume_of: "msg-1",
      debug: true,
    });
    expect(frames[1].retry_of).toBeUndefined();
    expect(frames[1].continue_of).toBeUndefined();
    // The failed turn stays as the record; the attempt is a new pending turn
    // under the same prompt - no second user bubble.
    expect(result.current.turns.map((t) => [t.status, t.isRetry ?? false])).toEqual([
      ["error", false],
      ["pending", true],
    ]);
    expect(result.current.turns[1].userText).toBe("bill the client");
    expect(frames[1].client_turn_id).toBe(result.current.turns[1].id);
  });

  it("the carry-on streams into the new turn and the answer closes it", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { can_continue: true });
    await act(async () => {
      result.current.resumeTurn(result.current.turns[0].id);
    });
    const newId = result.current.turns[1].id;
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", content: "Moved 5. ", turn_id: newId });
      ws.triggerFrame({ type: "text_chunk", content: "Done.", turn_id: newId });
    });
    expect(result.current.turns[1].responseText).toBe("Moved 5. Done.");
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Moved 5. Done.", turn_id: newId });
    });
    expect(result.current.turns.map((t) => t.status)).toEqual(["error", "done"]);
    expect(result.current.turns[1].responseText).toBe("Moved 5. Done.");
    expect(result.current.turns[1].canResume).toBeUndefined();
  });

  it("a Continue that fails again offers Continue again on the new attempt", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { can_continue: true });
    await act(async () => {
      result.current.resumeTurn(result.current.turns[0].id);
    });
    const newId = result.current.turns[1].id;
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        code: "llm_transient",
        detail: "Model down.",
        retryable: true,
        can_continue: true,
        user_message_id: "msg-1",
        turn_id: newId,
      });
    });
    expect(result.current.turns[1].status).toBe("error");
    expect(canResumeTurn(result.current.turns[1])).toBe(true);
    await act(async () => {
      result.current.resumeTurn(newId);
    });
    expect(ws.chatFrames()[2]).toMatchObject({ resume_of: "msg-1" });
  });

  it("a refused Continue ends as a plain error with no buttons", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { can_continue: true });
    await act(async () => {
      result.current.resumeTurn(result.current.turns[0].id);
    });
    const newId = result.current.turns[1].id;
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        code: "resume_not_allowed",
        detail: "That turn can't be continued.",
        retryable: false,
        turn_id: newId,
      });
    });
    const turn = result.current.turns[1];
    expect(turn.status).toBe("error");
    expect(canResumeTurn(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(false);
  });

  it("resumeTurn does nothing while a turn is pending or on a turn that is not latest", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, { can_continue: true });
    const failedId = result.current.turns[0].id;
    await act(async () => {
      result.current.setInputText("another question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(result.current.pending).toBe(true);
    await act(async () => {
      result.current.resumeTurn(failedId);
    });
    expect(ws.chatFrames().some((f) => "resume_of" in f)).toBe(false);
  });

  it("resumeTurn does nothing on a turn the server did not offer Continue for", async () => {
    const { result, ws } = await bootHook("conv-1");
    await sendAndFail(result, ws, {});
    await act(async () => {
      result.current.resumeTurn(result.current.turns[0].id);
    });
    expect(ws.chatFrames()).toHaveLength(1);
  });
});

describe("canResumeTurn", () => {
  const failed = {
    id: "t",
    userText: "q",
    traceEvents: [],
    responseText: "",
    errorDetail: "x",
    status: "error" as const,
    persona: null,
    consentState: null,
    credentialState: null,
    userMessageId: "msg-1",
    retryable: true,
    canResume: true,
  };

  it("needs a retryable failed turn, the server's word and the stored prompt's id", () => {
    expect(canResumeTurn(failed)).toBe(true);
    expect(canResumeTurn({ ...failed, retryable: false })).toBe(false);
    expect(canResumeTurn({ ...failed, canResume: false })).toBe(false);
    expect(canResumeTurn({ ...failed, canResume: undefined })).toBe(false);
    expect(canResumeTurn({ ...failed, userMessageId: null })).toBe(false);
    expect(canResumeTurn({ ...failed, status: "done" })).toBe(false);
  });
});

describe("buildHydratedTurns — Continue after a reload", () => {
  const retry = (over: Record<string, unknown>) =>
    ({ allowed: true, running: false, wrote_tools: [], can_continue: false, ...over }) as never;

  function failedConversation(retryField: unknown): MessageOut[] {
    return [
      msg({ sequence: 1, role: "user", id: "msg-1", retry: retryField as never }),
      msg({
        sequence: 2,
        role: "assistant",
        is_error: true,
        content: "An internal error occurred",
      }),
    ];
  }

  it("offers Continue when the server says the failed attempt kept its calls", () => {
    const [turn] = buildHydratedTurns(failedConversation(retry({ can_continue: true })));
    expect(turn.status).toBe("error");
    expect(turn.canResume).toBe(true);
    expect(canResumeTurn(turn)).toBe(true);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("offers Retry alone when it kept none", () => {
    const [turn] = buildHydratedTurns(failedConversation(retry({})));
    expect(canResumeTurn(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("offers neither while the prompt may still be running elsewhere", () => {
    const [turn] = buildHydratedTurns(
      failedConversation(retry({ allowed: false, running: true, can_continue: false }))
    );
    expect(canResumeTurn(turn)).toBe(false);
  });

  it("a hydrated Continue sends resume_of with the prompt's stored id", async () => {
    conversationMessages = failedConversation(retry({ can_continue: true }));
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages);
    });
    const turn = result.current.turns[0];
    await act(async () => {
      result.current.resumeTurn(turn.id);
    });
    expect(ws.chatFrames()[0]).toMatchObject({ resume_of: "msg-1", conversation_id: "conv-1" });
  });
});
