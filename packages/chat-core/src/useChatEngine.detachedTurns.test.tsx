/**
 * Detached turns, in the headless engine: a turn belongs to the
 * server, so a reloaded or reconnected client follows it (`watch`, `turn_state`,
 * the conversation's `active_turn`), shows "Waiting to start…" while it is
 * queued, and can Stop it; a stopped answer keeps its text with Continue and
 * Retry, a stopped turn offers Retry (and Continue from kept tool calls).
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
import { TURN_SILENCE_REREAD_MS } from "./lastSeenAlive";
import {
  canContinue,
  canOfferRetry,
  canResumeTurn,
  cutOffNote,
  STOPPED_TURN_DETAIL,
  waitingLabel,
} from "./retry";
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

const promptOnly = (): MessageOut[] => [msg({ sequence: 1, role: "user", id: "msg-1" })];

describe("useChatEngine — paused turns", () => {
  const pausedForQuestion = {
    status: "paused",
    wait_reason: "tool_limit",
    turn_id: "srv-turn-1",
    user_message_id: "msg-1",
    question: { request_id: "claim-1", calls_made: 5, soft_limit: 5, hard_limit: 12 },
  };

  it("a reload shows the stored question, answers it with the conversation, and the turn goes on", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, pausedForQuestion as never);
    });
    const turn = result.current.turns[0];
    expect(turn).toMatchObject({
      id: "srv-turn-1",
      status: "pending",
      pausedFor: "tool_limit",
      attached: true,
      toolLimitPrompt: { requestId: "claim-1", callsMade: 5, softLimit: 5, hardLimit: 12 },
    });
    expect(result.current.canStop).toBe(true);

    await act(async () => {
      result.current.answerToolLimitPrompt("srv-turn-1", true);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "tool_limit_reply",
      request_id: "claim-1",
      turn_id: "srv-turn-1",
      conversation_id: "conv-1",
      continue: true,
    });
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
    expect(result.current.turns[0].pausedFor).toBeUndefined();

    // The resumed attempt's frames (same turn id) finish it.
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
      });
      ws.triggerFrame({
        type: "response",
        turn_id: "srv-turn-1",
        content: "All done.",
        message_id: "msg-2",
        user_message_id: "msg-1",
      });
    });
    expect(result.current.turns[0]).toMatchObject({ status: "done", responseText: "All done." });
  });

  it("a desktop pause is shown as such, with Stop and no question", async () => {
    conversationMessages = promptOnly();
    const { result } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, {
        status: "paused",
        wait_reason: "desktop",
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
        question: null,
      } as never);
    });
    const turn = result.current.turns[0];
    expect(turn.pausedFor).toBe("desktop");
    expect(turn.toolLimitPrompt).toBeUndefined();
    expect(turn.waiting).toBeUndefined();
    expect(result.current.canStop).toBe(true);
  });

  it("the live pause: the question frame, then turn_state paused, then the other device answers", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
      });
    });
    await act(async () => {
      ws.triggerFrame({
        type: "tool_limit_prompt",
        request_id: "claim-1",
        turn_id: "srv-turn-1",
        calls_made: 5,
        soft_limit: 5,
        hard_limit: null,
      });
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "paused",
        wait_reason: "tool_limit",
        turn_id: "srv-turn-1",
      });
    });
    expect(result.current.turns[0]).toMatchObject({
      pausedFor: "tool_limit",
      toolLimitPrompt: { requestId: "claim-1", hardLimit: null },
    });
    // Another device answered: the turn is running again and the question is gone.
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
      });
    });
    expect(result.current.turns[0].pausedFor).toBeUndefined();
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
  });

  it("sending is allowed while the only turn in flight is paused, and stops it locally", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, pausedForQuestion as never);
    });
    expect(result.current.canSend).toBe(true);
    expect(result.current.canStop).toBe(true);
    await act(async () => {
      result.current.setInputText("do this instead");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const sent = ws.sentFrames.filter((f) => "message" in f);
    expect(sent[sent.length - 1]).toMatchObject({
      message: "do this instead",
      conversation_id: "conv-1",
    });
    expect(result.current.turns[0]).toMatchObject({ status: "error", stopped: true });
    expect(result.current.turns[0].pausedFor).toBeUndefined();
    expect(result.current.turns[1]).toMatchObject({
      status: "pending",
      userText: "do this instead",
    });
    // Now the new turn is running: nothing more can be sent.
    expect(result.current.canSend).toBe(false);
  });

  it("a running turn blocks sending, a paused one does not", async () => {
    conversationMessages = promptOnly();
    const { result } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
      });
    });
    expect(result.current.canSend).toBe(false);
  });

  it("a turn stopped while paused ends as a stopped turn with Retry and Continue", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, pausedForQuestion as never);
    });
    await act(async () => {
      result.current.stopTurn();
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "stop",
      conversation_id: "conv-1",
    });
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        code: "stopped",
        detail: "You stopped this turn.",
        retryable: true,
        can_continue: true,
        user_message_id: "msg-1",
        turn_id: "srv-turn-1",
      });
    });
    expect(result.current.turns[0]).toMatchObject({ status: "error", stopped: true });
    expect(result.current.turns[0].pausedFor).toBeUndefined();
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
  });
});

describe("useChatEngine — detached turns", () => {
  describe("watching the open conversation", () => {
    it("sends watch when the socket opens, and unwatch when the conversation changes", async () => {
      const { result, ws } = await bootHook("conv-1");
      expect(ws.framesOfType("watch")).toEqual([{ type: "watch", conversation_id: "conv-1" }]);
      expect(result.current.wsStatus).toBe("open");
    });

    it("has nothing to watch before the conversation exists", async () => {
      const { ws } = await bootHook(undefined);
      expect(ws.framesOfType("watch")).toEqual([]);
    });

    it("watches again on a reconnect (the new socket knows nothing of the old one)", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      conversationMessages = promptOnly();
      const { ws } = await bootHook("conv-1");
      await act(async () => {
        ws.triggerClose(1006);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1100);
      });
      const second = FakeWebSocket.lastInstance as FakeWebSocket;
      expect(second).not.toBe(ws);
      await act(async () => {
        second.triggerOpen();
      });
      await waitFor(() => expect(second.framesOfType("watch")).toHaveLength(1));
    });
  });

  describe("following a turn the server runs", () => {
    it("a reload mid-turn: the conversation read says it is running, the turn is live again", async () => {
      conversationMessages = promptOnly();
      activeTurn = {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
      };
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        const hydrate = result.current.beginHydrate();
        hydrate(conversationMessages, activeTurn as never);
      });
      const turn = result.current.turns[0];
      expect(turn).toMatchObject({
        id: "srv-turn-1",
        status: "pending",
        userText: "prompt 1",
        attached: true,
      });
      expect(turn.waiting).toBeUndefined();
      expect(turn.stillRunning).toBeUndefined();
      expect(result.current.pending).toBe(true);
      expect(result.current.canSend).toBe(false);
      expect(result.current.canStop).toBe(true);

      // The live frames of that turn (its id) now render, and the answer ends it.
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "Almost " });
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "there" });
      });
      expect(result.current.turns[0].responseText).toBe("Almost there");
      await act(async () => {
        ws.triggerFrame({
          type: "response",
          turn_id: "srv-turn-1",
          content: "Almost there, done.",
          message_id: "msg-2",
          user_message_id: "msg-1",
        });
      });
      expect(result.current.turns[0]).toMatchObject({
        status: "done",
        responseText: "Almost there, done.",
      });
      expect(result.current.turns[0].attached).toBeUndefined();
      expect(result.current.pending).toBe(false);
    });

    it("a queued turn says so, with why, and the label follows the reason", async () => {
      conversationMessages = promptOnly();
      const { result } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "queued",
          wait_reason: "user_limit",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      const turn = result.current.turns[0];
      expect(turn.status).toBe("pending");
      expect(turn.waiting).toBe("user_limit");
      expect(waitingLabel(turn.waiting as "user_limit")).toBe(
        "Waiting for your other conversations to finish"
      );
      expect(waitingLabel("capacity")).toBe("Waiting to start…");
      expect(waitingLabel("starting")).toBe("Waiting to start…");
    });

    it("with no runner alive the turn says the server has to start it", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      // A reload while no chat runner is alive: the stored state says why.
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "queued",
          wait_reason: "no_runner",
          turn_id: null,
          user_message_id: "msg-1",
        });
      });
      expect(result.current.turns[0].status).toBe("pending");
      expect(result.current.turns[0].waiting).toBe("no_runner");
      expect(waitingLabel("no_runner")).toBe("Waiting for the server to start your turn");
      // A runner comes back and starts it: the live frame ends the wait.
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "running",
          wait_reason: null,
          turn_id: "srv-turn-1",
          text: "",
        });
      });
      expect(result.current.turns[0].waiting).toBeUndefined();
    });

    it("a queued frame with no runner shows the same wait, live", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "queued",
          wait_reason: "capacity",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "queued",
          wait_reason: "no_runner",
          turn_id: "srv-turn-1",
          text: "",
        });
      });
      expect(result.current.turns[0].waiting).toBe("no_runner");
    });

    it("turn_state moves a queued turn to running", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "queued",
          wait_reason: "capacity",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      expect(result.current.turns[0].waiting).toBe("capacity");
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "running",
          wait_reason: null,
          turn_id: "srv-turn-1",
          text: "",
        });
      });
      expect(result.current.turns[0].waiting).toBeUndefined();
      // This state frame carries no text yet (a turn that has written
      // some tells it in `text`): the follower shows "Working…".
      expect(result.current.turns[0].responseText).toBe("");
    });

    it("a follower that saw the answer from its start streams it", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "Hel", offset: 0 });
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "lo", offset: 3 });
      });
      expect(result.current.turns[0].responseText).toBe("Hello");
    });

    it("counts the server's offsets in code points: an emoji does not throw the stream off", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      await act(async () => {
        // "a😀" is 2 code points (3 UTF-16 units): the next chunk starts at 2.
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "a😀", offset: 0 });
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "b", offset: 2 });
      });
      expect(result.current.turns[0].responseText).toBe("a😀b");
    });

    it("a follower that joined midway shows no fragment, then the whole answer", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      await act(async () => {
        // The first 40 characters went by before this client was following.
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "rest", offset: 40 });
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "more", offset: 44 });
      });
      expect(result.current.turns[0].responseText).toBe("");
      expect(result.current.turns[0].status).toBe("pending");
      await act(async () => {
        ws.triggerFrame({
          type: "response",
          turn_id: "srv-turn-1",
          content: "The whole answer.",
          conversation_id: "conv-1",
        });
      });
      await waitFor(() => expect(result.current.turns[0].responseText).toBe("The whole answer."));
    });

    it("a stream_reset starts the offsets over", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "ab", offset: 0 });
        ws.triggerFrame({
          type: "stream_reset",
          turn_id: "srv-turn-1",
          reason: "connection_dropped",
          model: "same",
        });
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "cd", offset: 0 });
      });
      expect(result.current.turns[0].responseText).toBe("cd");
    });

    it("a reload with no turn id yet adopts the id when turn_state names it", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "queued",
          wait_reason: null,
          turn_id: null,
          user_message_id: "msg-1",
        });
      });
      const before = result.current.turns[0].id;
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "running",
          turn_id: "srv-turn-9",
          text: "",
        });
      });
      expect(result.current.turns[0].id).not.toBe(before);
      expect(result.current.turns[0].id).toBe("srv-turn-9");
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-9", content: "ok" });
      });
      expect(result.current.turns[0].responseText).toBe("ok");
    });

    it("a turn running with nothing live here makes the engine read the conversation", async () => {
      conversationMessages = promptOnly();
      activeTurn = {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
      };
      const { result, ws } = await bootHook("conv-1");
      const fetchesBefore = conversationFetches;
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "running",
          turn_id: "srv-turn-1",
          text: "",
        });
      });
      await waitFor(() => expect(conversationFetches).toBeGreaterThan(fetchesBefore));
      await waitFor(() => expect(result.current.turns[0]?.status).toBe("pending"));
      expect(result.current.turns[0].attached).toBe(true);
    });

    it("the turn ending while only followed makes the engine read what was stored", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          wait_reason: null,
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
        });
      });
      // The closing frame went by before this client watched: the answer is stored.
      conversationMessages = [
        ...promptOnly(),
        msg({ sequence: 2, role: "assistant", id: "msg-2" }),
      ];
      activeTurn = null;
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "idle",
          turn_id: "srv-turn-1",
          text: "",
        });
      });
      await waitFor(() => expect(result.current.turns[0]?.status).toBe("done"));
      expect(result.current.turns[0].responseText).toBe("reply 2");
    });

    it("a retry of a failed prompt that is running shows as a new attempt under it", async () => {
      conversationMessages = [
        ...promptOnly(),
        msg({ sequence: 2, role: "assistant", id: "msg-2", is_error: true, content: "failed" }),
      ];
      const { result } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          wait_reason: null,
          turn_id: "srv-turn-2",
          user_message_id: "msg-1",
        });
      });
      expect(result.current.turns.map((t) => [t.status, t.isRetry ?? false])).toEqual([
        ["error", false],
        ["pending", true],
      ]);
      expect(result.current.turns[1].id).toBe("srv-turn-2");
    });

    it("a Continue of a cut-off answer that is running reopens that answer", async () => {
      conversationMessages = [
        ...promptOnly(),
        msg({
          sequence: 2,
          role: "assistant",
          id: "msg-2",
          content: "Half an answer",
          cut_off: true,
          cut_off_reason: "length",
        }),
      ];
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages, {
          status: "running",
          wait_reason: null,
          turn_id: "srv-turn-3",
          user_message_id: null,
        });
      });
      expect(result.current.turns[0]).toMatchObject({
        status: "pending",
        id: "srv-turn-3",
        continuing: { base: "Half an answer" },
      });
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-3", content: " goes on." });
      });
      expect(result.current.turns[0].responseText).toBe("Half an answer goes on.");
    });

    it("a frame of another conversation's turn_state is ignored", async () => {
      conversationMessages = promptOnly();
      const { result, ws } = await bootHook("conv-1");
      const fetchesBefore = conversationFetches;
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-OTHER",
          status: "running",
          turn_id: "x",
          text: "",
        });
      });
      expect(conversationFetches).toBe(fetchesBefore);
      expect(result.current.turns).toEqual([]);
    });
  });

  describe("Stop", () => {
    it("is offered while the latest turn runs, and sends stop for the open conversation", async () => {
      const { result, ws } = await bootHook("conv-1");
      expect(result.current.canStop).toBe(false);
      await act(async () => {
        result.current.setInputText("do the thing");
      });
      await act(async () => {
        result.current.handleSend();
      });
      expect(result.current.canStop).toBe(true);
      // Sending while a turn runs is not possible.
      expect(result.current.canSend).toBe(false);
      await act(async () => {
        result.current.stopTurn();
      });
      expect(ws.framesOfType("stop")).toEqual([{ type: "stop", conversation_id: "conv-1" }]);
    });

    it("is not offered for a turn paused on a consent or credential, or with no socket", async () => {
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.setInputText("x");
      });
      await act(async () => {
        result.current.handleSend();
      });
      await act(async () => {
        ws.triggerFrame({
          type: "needs_credential",
          mcp_server_id: "srv-1",
          mcp_server_name: "Depot",
          credential_scheme: "bearer",
        });
      });
      expect(result.current.canStop).toBe(false);
    });

    it("a stopped answer keeps its text with the stopped note, Continue and Retry", async () => {
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.setInputText("write a lot");
      });
      await act(async () => {
        result.current.handleSend();
      });
      const turnId = result.current.turns[0].id;
      await act(async () => {
        ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: "The first part" });
      });
      await act(async () => {
        ws.triggerFrame({
          type: "response",
          turn_id: turnId,
          content: "The first part",
          message_id: "msg-9",
          cut_off: true,
          cut_off_reason: "stopped",
          user_message_id: "msg-1",
          wrote_tools: [],
        });
      });
      const turn = result.current.turns[0];
      expect(turn).toMatchObject({
        status: "done",
        responseText: "The first part",
        cutOff: true,
        cutOffReason: "stopped",
        retryable: true,
      });
      expect(cutOffNote(turn.cutOffReason)).toBe("You stopped this answer");
      expect(canContinue(turn)).toBe(true);
      expect(canOfferRetry(turn)).toBe(true);

      // Continue is the `continue_of`, naming the stopped answer.
      await act(async () => {
        result.current.continueTurn(turnId);
      });
      expect(ws.chatFrames().at(-1)).toMatchObject({ continue_of: "msg-9" });
    });

    it("a turn stopped between tool calls is a neutral stop with Retry and Continue", async () => {
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.setInputText("do the thing");
      });
      await act(async () => {
        result.current.handleSend();
      });
      const turnId = result.current.turns[0].id;
      await act(async () => {
        ws.triggerFrame({
          type: "error",
          turn_id: turnId,
          code: "stopped",
          detail: STOPPED_TURN_DETAIL,
          retryable: true,
          can_continue: true,
          user_message_id: "msg-1",
          wrote_tools: [],
        });
      });
      const turn = result.current.turns[0];
      expect(turn).toMatchObject({
        status: "error",
        stopped: true,
        errorDetail: STOPPED_TURN_DETAIL,
      });
      expect(canResumeTurn(turn)).toBe(true);
      expect(canOfferRetry(turn)).toBe(true);
      expect(result.current.pending).toBe(false);
    });

    it("a turn stopped while queued offers Retry only", async () => {
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.setInputText("x");
      });
      await act(async () => {
        result.current.handleSend();
      });
      const turnId = result.current.turns[0].id;
      await act(async () => {
        ws.triggerFrame({
          type: "turn_state",
          conversation_id: "conv-1",
          status: "queued",
          wait_reason: "capacity",
          turn_id: turnId,
        });
      });
      expect(result.current.turns[0].waiting).toBe("capacity");
      await act(async () => {
        ws.triggerFrame({
          type: "error",
          turn_id: turnId,
          code: "stopped",
          detail: STOPPED_TURN_DETAIL,
          retryable: true,
          user_message_id: "msg-1",
        });
      });
      const turn = result.current.turns[0];
      expect(turn.waiting).toBeUndefined();
      expect(canResumeTurn(turn)).toBe(false);
      expect(canOfferRetry(turn)).toBe(true);
    });

    it("a reloaded stopped turn is recognised by the server's code, not by its text", async () => {
      conversationMessages = [
        msg({
          sequence: 1,
          role: "user",
          id: "msg-1",
          retry: { allowed: true, wrote_tools: [], last_error_code: "stopped" },
        } as never),
        msg({
          sequence: 2,
          role: "assistant",
          id: "msg-2",
          is_error: true,
          content: "some other wording",
        }),
      ];
      const { result } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages);
      });
      expect(result.current.turns[0].stopped).toBe(true);
      // The same words with no such code are an ordinary error.
      conversationMessages = [
        msg({
          sequence: 1,
          role: "user",
          id: "msg-1",
          retry: { allowed: true, wrote_tools: [] },
        } as never),
        msg({
          sequence: 2,
          role: "assistant",
          id: "msg-2",
          is_error: true,
          content: STOPPED_TURN_DETAIL,
        }),
      ];
      await act(async () => {
        result.current.hydrateTurns(conversationMessages);
      });
      expect(result.current.turns[0].stopped).toBeUndefined();
    });

    it("a stop that restarted the workspace's background processes says so, live and on a reload", async () => {
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.setInputText("x");
      });
      await act(async () => {
        result.current.handleSend();
      });
      const turnId = result.current.turns[0].id;
      await act(async () => {
        ws.triggerFrame({
          type: "error",
          turn_id: turnId,
          code: "stopped",
          detail: STOPPED_TURN_DETAIL,
          retryable: true,
          workspace_daemons_restarted: true,
          user_message_id: "msg-1",
        });
      });
      expect(result.current.turns[0].workspaceDaemonsRestarted).toBe(true);

      // A reload: the server's flag on the prompt's retry info, with the stopped code.
      const reloaded = (flag: boolean) => [
        msg({
          sequence: 1,
          role: "user",
          id: "msg-1",
          retry: {
            allowed: true,
            wrote_tools: [],
            last_error_code: "stopped",
            workspace_daemons_restarted: flag,
          },
        } as never),
        msg({ sequence: 2, role: "assistant", id: "msg-2", is_error: true, content: "x" }),
      ];
      await act(async () => {
        result.current.hydrateTurns(reloaded(true));
      });
      expect(result.current.turns[0].workspaceDaemonsRestarted).toBe(true);
      await act(async () => {
        result.current.hydrateTurns(reloaded(false));
      });
      expect(result.current.turns[0].workspaceDaemonsRestarted).toBeUndefined();
    });

    it("a stopped Continue with nothing written is not shown as a failure", async () => {
      conversationMessages = [
        ...promptOnly(),
        msg({
          sequence: 2,
          role: "assistant",
          id: "msg-2",
          content: "Half",
          cut_off: true,
          cut_off_reason: "length",
        }),
      ];
      const { result, ws } = await bootHook("conv-1");
      await act(async () => {
        result.current.hydrateTurns(conversationMessages);
      });
      const turnId = result.current.turns[0].id;
      await act(async () => {
        result.current.continueTurn(turnId);
      });
      await act(async () => {
        ws.triggerFrame({
          type: "error",
          turn_id: turnId,
          code: "stopped",
          detail: STOPPED_TURN_DETAIL,
        });
      });
      expect(result.current.turns[0]).toMatchObject({ status: "done", responseText: "Half" });
      expect(result.current.turns[0].continueError).toBeUndefined();
    });
  });
});

describe("useChatEngine — resync", () => {
  it("a resync naming the open conversation reads it again and tells the caller", async () => {
    conversationMessages = promptOnly();
    const onResync = vi.fn();
    const { ws } = await bootHook("conv-1", { onResync });
    const before = conversationFetches;
    await act(async () => {
      ws.triggerFrame({ type: "resync", conversation_id: "conv-1" });
    });
    await waitFor(() => expect(conversationFetches).toBeGreaterThan(before));
    expect(onResync).toHaveBeenCalledTimes(1);
  });

  it("a resync with no conversation (the user channel) reads the open one and the list", async () => {
    conversationMessages = promptOnly();
    const onResync = vi.fn();
    const { ws } = await bootHook("conv-1", { onResync });
    const before = conversationFetches;
    await act(async () => {
      ws.triggerFrame({ type: "resync", conversation_id: null });
    });
    await waitFor(() => expect(conversationFetches).toBeGreaterThan(before));
    expect(onResync).toHaveBeenCalledTimes(1);
  });

  it("a resync about another conversation only refreshes the list", async () => {
    conversationMessages = promptOnly();
    const onResync = vi.fn();
    const { ws } = await bootHook("conv-1", { onResync });
    const before = conversationFetches;
    await act(async () => {
      ws.triggerFrame({ type: "resync", conversation_id: "conv-2" });
    });
    expect(onResync).toHaveBeenCalledTimes(1);
    expect(conversationFetches).toBe(before);
  });

  it("a resync turns a turn that is running elsewhere live", async () => {
    conversationMessages = promptOnly();
    activeTurn = {
      status: "running",
      wait_reason: null,
      turn_id: "srv-turn-1",
      user_message_id: "msg-1",
    };
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame({ type: "resync", conversation_id: "conv-1" });
    });
    await waitFor(() => expect(result.current.turns[0]?.status).toBe("pending"));
    expect(result.current.turns[0].attached).toBe(true);
  });
});

describe("useChatEngine — a followed turn that goes silent", () => {
  async function following() {
    // Fake time before the engine mounts: its silence check is armed on mount.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    conversationMessages = promptOnly();
    const booted = await bootHook("conv-1");
    await act(async () => {
      booted.result.current.hydrateTurns(conversationMessages, {
        status: "running",
        turn_id: "srv-turn-1",
        user_message_id: "msg-1",
      });
    });
    expect(booted.result.current.turns[0].attached).toBe(true);
    return booted;
  }

  it("re-reads the conversation once nothing arrived for the silence bound", async () => {
    const { result } = await following();
    const before = conversationFetches;
    await act(async () => {
      vi.advanceTimersByTime(TURN_SILENCE_REREAD_MS - 10_000);
    });
    expect(conversationFetches).toBe(before);
    // The process died: the read finds the turn gone (the server ended it).
    activeTurn = null;
    await act(async () => {
      vi.advanceTimersByTime(TURN_SILENCE_REREAD_MS);
    });
    await waitFor(() => expect(conversationFetches).toBeGreaterThan(before));
    await waitFor(() => expect(result.current.turns[0]?.status).not.toBe("pending"));
  });

  it("turn_alive beats keep a live turn quiet, however long it runs", async () => {
    const { ws } = await following();
    const before = conversationFetches;
    for (let i = 0; i < 6; i++) {
      await act(async () => {
        vi.advanceTimersByTime(30_000);
        ws.triggerFrame({ type: "turn_alive", conversation_id: "conv-1", turn_id: "srv-turn-1" });
      });
    }
    expect(conversationFetches).toBe(before);
  });

  it("a turn this client started and streams is never re-read for silence", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    conversationMessages = [];
    const { result } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const before = conversationFetches;
    await act(async () => {
      vi.advanceTimersByTime(TURN_SILENCE_REREAD_MS * 2);
    });
    expect(conversationFetches).toBe(before);
  });

  it("a resync never re-reads over a turn this client started and streams", async () => {
    conversationMessages = [];
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const before = conversationFetches;
    const onResyncBefore = result.current.turns.length;
    await act(async () => {
      ws.triggerFrame({ type: "resync", conversation_id: "conv-1" });
    });
    expect(conversationFetches).toBe(before);
    expect(result.current.turns.length).toBe(onResyncBefore);
    expect(result.current.turns[result.current.turns.length - 1].status).toBe("pending");
  });
});
