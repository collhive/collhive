/**
 * A tool that asks before running: a `tool_confirm_prompt` frame puts
 * the card on the (paused) turn, `respondToolConfirm` sends the `tool_confirm_reply`
 * (with the prompt's `request_id`) and drops the card, the card goes when the turn
 * ends, is stopped or goes on, and a reload brings it back from `active_turn.confirm`.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the WebSocket
 * transport and `fetch` are faked.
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
    result.current.setInputText("ship 40 units to the depot");
  });
  await act(async () => {
    result.current.handleSend();
  });
  const sent = ws.sentFrames.filter((f) => "message" in f);
  const turnId = sent[sent.length - 1].client_turn_id as string;
  return { result, ws, turnId };
}

async function bootHook() {
  const { result } = renderHook(() => useChatEngine(vi.fn(), { conversationId: "conv-1" }), {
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
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

function card(turnId: string, extra: Record<string, unknown> = {}) {
  return {
    type: "tool_confirm_prompt",
    request_id: "req-1",
    turn_id: turnId,
    tool: "transfer",
    server: "Inventory",
    arguments: [
      { name: "to", value: "savings", truncated: false },
      { name: "note", value: "xxxxxxxx", truncated: true },
    ],
    more_arguments: 2,
    ...extra,
  };
}

const CARD_STATE = {
  requestId: "req-1",
  tool: "transfer",
  server: "Inventory",
  arguments: [
    { name: "to", value: "savings", truncated: false },
    { name: "note", value: "xxxxxxxx", truncated: true },
  ],
  moreArguments: 2,
  dontAskAgainOffered: false,
  destructive: false,
};

describe("useChatEngine — tool_confirm_prompt", () => {
  it("puts the card on the turn and marks it paused for the answer", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    expect(result.current.turns[0].toolConfirmPrompt).toEqual(CARD_STATE);
    expect(result.current.turns[0].pausedFor).toBe("tool_confirm");
    expect(result.current.turns[0].status).toBe("pending");
  });

  it("Approve sends tool_confirm_reply with the request id and drops the card", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      result.current.respondToolConfirm(turnId, true);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "tool_confirm_reply",
      request_id: "req-1",
      turn_id: turnId,
      conversation_id: "conv-1",
      approved: true,
    });
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
    expect(result.current.turns[0].pausedFor).toBeUndefined();
    expect(result.current.turns[0].status).toBe("pending");
  });

  it("carries the offer flags from the frame, and Approve and don't ask again sets dont_ask_again", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId, { dont_ask_again_offered: true, destructive: true }));
    });
    expect(result.current.turns[0].toolConfirmPrompt).toMatchObject({
      dontAskAgainOffered: true,
      destructive: true,
    });
    await act(async () => {
      result.current.respondToolConfirm(turnId, true, true);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "tool_confirm_reply",
      request_id: "req-1",
      turn_id: turnId,
      conversation_id: "conv-1",
      approved: true,
      dont_ask_again: true,
    });
  });

  it("Decline sends approved false", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      result.current.respondToolConfirm(turnId, false);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toMatchObject({
      type: "tool_confirm_reply",
      approved: false,
    });
  });

  it("does nothing when the turn has no card", async () => {
    const { result, ws, turnId } = await bootAndSend();
    const before = ws.sentFrames.length;
    await act(async () => {
      result.current.respondToolConfirm(turnId, true);
    });
    expect(ws.sentFrames).toHaveLength(before);
  });

  it("keeps the card until it is answered", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "paused",
        wait_reason: "tool_confirm",
        turn_id: turnId,
      });
    });
    expect(result.current.turns[0].toolConfirmPrompt).toEqual(CARD_STATE);
    expect(result.current.turns[0].pausedFor).toBe("tool_confirm");
  });

  it("drops the card when the turn ends", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "Shipped 40 units to the depot.",
      });
    });
    expect(result.current.turns[0].status).toBe("done");
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
    expect(result.current.turns[0].pausedFor).toBeUndefined();
  });

  it("drops the card on an error frame", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      ws.triggerFrame({ type: "error", turn_id: turnId, detail: "boom" });
    });
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
  });

  it("drops an unanswered card when the turn is stopped", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      result.current.stopTurn();
    });
    await act(async () => {
      ws.triggerFrame({ type: "error", turn_id: turnId, code: "stopped", detail: "Stopped" });
    });
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
  });

  it("ignores a card for another turn", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card("someone-else"));
    });
    expect(result.current.turns[0].id).toBe(turnId);
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
  });

  it("a turn_state that is no longer paused for the card clears it", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(card(turnId));
    });
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "running",
        turn_id: turnId,
        text: "",
      });
    });
    expect(result.current.turns[0].toolConfirmPrompt).toBeUndefined();
    expect(result.current.turns[0].pausedFor).toBeUndefined();
  });
});

function stored(extra: Record<string, unknown>) {
  return {
    id: "msg-x",
    sequence: 1,
    role: "user",
    content: "move 40",
    created_at: "2026-10-31T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    files: [],
    ...extra,
  };
}

describe("useChatEngine — a reload", () => {
  it("shows an unanswered card again from the stored active turn, and answers it", async () => {
    const { result, ws } = await bootHook();
    await act(async () => {
      result.current.hydrateTurns(
        [stored({ id: "msg-1" })] as never,
        {
          status: "paused",
          wait_reason: "tool_confirm",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
          question: null,
          choice: null,
          confirm: {
            request_id: "claim-1",
            tool: "transfer",
            server: "Inventory",
            arguments: [{ name: "to", value: "savings", truncated: false }],
            more_arguments: 0,
          },
        } as never
      );
    });
    expect(result.current.turns[0]).toMatchObject({
      id: "srv-turn-1",
      status: "pending",
      pausedFor: "tool_confirm",
      attached: true,
      toolConfirmPrompt: {
        requestId: "claim-1",
        tool: "transfer",
        server: "Inventory",
        arguments: [{ name: "to", value: "savings", truncated: false }],
        moreArguments: 0,
      },
    });
    expect(result.current.canStop).toBe(true);
    await act(async () => {
      result.current.respondToolConfirm("srv-turn-1", true);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toMatchObject({
      type: "tool_confirm_reply",
      request_id: "claim-1",
      turn_id: "srv-turn-1",
      approved: true,
    });
  });

  const storedPause = (confirm: Record<string, unknown>) =>
    ({
      status: "paused",
      wait_reason: "tool_confirm",
      turn_id: "srv-turn-1",
      user_message_id: "msg-1",
      question: null,
      choice: null,
      confirm: {
        request_id: "claim-1",
        tool: "transfer",
        server: "Inventory",
        arguments: [],
        more_arguments: 0,
        ...confirm,
      },
    }) as never;

  it("carries dont_ask_again_offered and destructive from the stored pause", async () => {
    const { result } = await bootHook();
    await act(async () => {
      result.current.hydrateTurns(
        [stored({ id: "msg-1" })] as never,
        storedPause({ dont_ask_again_offered: true, destructive: true })
      );
    });
    expect(result.current.turns[0].toolConfirmPrompt).toMatchObject({
      dontAskAgainOffered: true,
      destructive: true,
    });
  });

  it("a stored pause without the fields offers nothing and is not destructive", async () => {
    const { result } = await bootHook();
    await act(async () => {
      result.current.hydrateTurns([stored({ id: "msg-1" })] as never, storedPause({}));
    });
    expect(result.current.turns[0].toolConfirmPrompt).toMatchObject({
      dontAskAgainOffered: false,
      destructive: false,
    });
  });
});
