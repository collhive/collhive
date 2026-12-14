/**
 * A page reloaded while a turn is answering shows the text written
 * so far at once and goes on from there, with no text twice and none missing:
 * the server's `turn_state` snapshot (`text`) and its live `text_chunk` frames
 * (each says where it starts, `offset`, in code points) arrive in either order,
 * and before or after the conversation is read.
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

function chunk(content: string, offset: number | undefined, turnId = "srv-turn-1") {
  return {
    type: "text_chunk",
    turn_id: turnId,
    content,
    ...(offset === undefined ? {} : { offset }),
  };
}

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

describe("useChatEngine - reattaching to a turn that is answering", () => {
  it("a reload shows the text so far at once, and the next chunk continues it", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    // The socket opened: the watch is answered with the snapshot - nothing is
    // followed here yet, so the engine reads the conversation.
    await act(async () => {
      ws.triggerFrame(turnState("Hello w\u00f6rld \u{1F600}"));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0]).toMatchObject({
      status: "pending",
      responseText: "Hello w\u00f6rld \u{1F600}",
      streamedChars: 13,
    });
    await act(async () => {
      ws.triggerFrame(chunk(" and on", 13));
    });
    expect(result.current.turns[0].responseText).toBe("Hello w\u00f6rld \u{1F600} and on");
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: "srv-turn-1",
        content: "Hello w\u00f6rld \u{1F600} and on!",
      });
    });
    expect(result.current.turns[0]).toMatchObject({
      status: "done",
      responseText: "Hello w\u00f6rld \u{1F600} and on!",
    });
  });

  it("chunks that arrive before the conversation is read are merged with no text twice", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      // Published while the snapshot was being asked for: two the snapshot
      // already covers, one that straddles its end (the bus merges neighbours),
      // and the one after it - all before the turn_state frame.
      ws.triggerFrame(chunk("abc", 0));
      ws.triggerFrame(chunk("defg", 3));
      ws.triggerFrame(chunk("fghij", 5));
      ws.triggerFrame(chunk("klm", 10));
    });
    // No turn to take them yet: nothing shows.
    expect(result.current.turns).toHaveLength(0);
    await act(async () => {
      ws.triggerFrame(turnState("abcdefg"));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    // "abcdefg" + the tail of the straddling chunk ("hij") + "klm".
    expect(result.current.turns[0].responseText).toBe("abcdefghijklm");
    expect(result.current.turns[0].streamedChars).toBe(13);
  });

  it("a chunk that is ahead of the text waits for the snapshot that covers the gap", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    // The conversation read (here by the shell) comes first ...
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      // ... then a chunk after the snapshot's text, before the snapshot itself.
      ws.triggerFrame(chunk("world", 6));
    });
    expect(result.current.turns[0].responseText).toBe("");
    expect(result.current.turns[0].heldChunks).toEqual([{ offset: 6, content: "world" }]);
    await act(async () => {
      ws.triggerFrame(turnState("Hello "));
    });
    expect(result.current.turns[0].responseText).toBe("Hello world");
    expect(result.current.turns[0].heldChunks).toBeUndefined();
  });

  it("a Continue's resumed reset returns to the text it continues, not to nothing", async () => {
    conversationMessages = [
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({
        sequence: 2,
        role: "assistant",
        id: "msg-2",
        content: "The first half",
        cut_off: true,
        cut_off_reason: "length",
      } as never),
    ];
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-2",
        user_message_id: null,
      } as never);
    });
    await act(async () => {
      ws.triggerFrame(chunk(" and a first try", 0, "srv-turn-2"));
    });
    expect(result.current.turns[0].responseText).toBe("The first half and a first try");
    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "srv-turn-2",
        reason: "resumed",
        model: "same",
      });
    });
    expect(result.current.turns[0]).toMatchObject({
      responseText: "The first half",
      streamedChars: 0,
    });
    expect(result.current.turns[0].regenerating).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(chunk(" and the rest.", 0, "srv-turn-2"));
    });
    expect(result.current.turns[0].responseText).toBe("The first half and the rest.");
  });

  it("a second read of the same running turn keeps the text already on screen", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(turnState("Hello"));
    });
    await waitFor(() => expect(result.current.turns[0]?.responseText).toBe("Hello"));
    await act(async () => {
      ws.triggerFrame(chunk(" world", 5));
    });
    // The shell's own read of the conversation lands after the engine's.
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    expect(result.current.turns[0]).toMatchObject({
      attached: true,
      responseText: "Hello world",
      streamedChars: 11,
    });
    await act(async () => {
      ws.triggerFrame(chunk("!", 11));
    });
    expect(result.current.turns[0].responseText).toBe("Hello world!");
  });

  it("a second read while a chunk is held keeps the chunk", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      ws.triggerFrame(chunk("world", 6));
    });
    expect(result.current.turns[0].heldChunks).toEqual([{ offset: 6, content: "world" }]);
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      ws.triggerFrame(turnState("Hello "));
    });
    await act(async () => {
      ws.triggerFrame(chunk("!", 11));
    });
    expect(result.current.turns[0].responseText).toBe("Hello world!");
  });

  it("a stream_reset before the conversation is read drops what was kept before it", async () => {
    conversationMessages = promptOnly();
    activeTurn = RUNNING;
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      ws.triggerFrame(chunk("abc", 0));
      ws.triggerFrame(chunk("def", 3));
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "srv-turn-1",
        reason: "model_error",
        model: "same",
      });
      ws.triggerFrame(chunk("XYZW", 0));
      ws.triggerFrame(chunk("UVWXY", 4));
      ws.triggerFrame(chunk("!!", 9));
    });
    await act(async () => {
      ws.triggerFrame(turnState(""));
    });
    await waitFor(() => expect(result.current.turns[0]?.attached).toBe(true));
    expect(result.current.turns[0].responseText).toBe("XYZWUVWXY!!");
  });

  it("a snapshot taken before a stream_reset that arrives after it is ignored", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "srv-turn-1",
        reason: "model_error",
        model: "same",
      });
      ws.triggerFrame(chunk("New", 0));
      // The owner's answer, taken before the reset, is late.
      ws.triggerFrame(turnState("The discarded old answer"));
    });
    expect(result.current.turns[0].responseText).toBe("New");
  });

  it("a resumed attempt (same turn id, offsets from 0) leaves only its own text, followed or not", async () => {
    const pre = "P".repeat(130);
    const resumed = {
      type: "stream_reset",
      turn_id: "srv-turn-1",
      reason: "resumed",
      model: "same",
    };
    // A client that follows the turn (a reload, a second tab).
    conversationMessages = promptOnly();
    const followed = await bootHook("conv-1");
    await act(async () => {
      followed.result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      followed.ws.triggerFrame(turnState(pre));
    });
    await act(async () => {
      followed.ws.triggerFrame({ ...turnState(""), status: "paused", wait_reason: "tool_limit" });
      followed.ws.triggerFrame({ ...turnState(""), status: "queued", wait_reason: "starting" });
      followed.ws.triggerFrame(turnState(""));
      followed.ws.triggerFrame(resumed);
      followed.ws.triggerFrame(chunk("N".repeat(100), 0));
      followed.ws.triggerFrame(chunk("M".repeat(100), 100));
    });
    expect(followed.result.current.turns[0].responseText).toBe("N".repeat(100) + "M".repeat(100));
    // No "regenerating" note: nothing was regenerated.
    expect(followed.result.current.turns[0].regenerating).toBeUndefined();
  });

  it("the client that started the turn also ends with only the resumed attempt's text", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("hi");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const turnId = result.current.turns[0].id;
    await act(async () => {
      ws.triggerFrame(chunk("P".repeat(130), 0, turnId));
      ws.triggerFrame({ type: "stream_reset", turn_id: turnId, reason: "resumed", model: "same" });
      ws.triggerFrame(chunk("N".repeat(100), 0, turnId));
      ws.triggerFrame(chunk("M".repeat(100), 100, turnId));
    });
    expect(result.current.turns[0].responseText).toBe("N".repeat(100) + "M".repeat(100));
    expect(result.current.turns[0].regenerating).toBeUndefined();
  });

  it("a snapshot the turn is already past never shortens the text on screen", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      ws.triggerFrame(turnState("Hello"));
      ws.triggerFrame(chunk(" world", 5));
    });
    expect(result.current.turns[0].responseText).toBe("Hello world");
    await act(async () => {
      // The state frame the owner sends as the turn goes on, or a late reply.
      ws.triggerFrame(turnState(""));
      ws.triggerFrame(turnState("Hel"));
    });
    expect(result.current.turns[0].responseText).toBe("Hello world");
  });

  it("a stream_reset after a reattach clears the text and what was held", async () => {
    conversationMessages = promptOnly();
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, RUNNING as never);
    });
    await act(async () => {
      ws.triggerFrame(turnState("The dropped answer"));
      ws.triggerFrame(chunk("far ahead", 99));
    });
    expect(result.current.turns[0].heldChunks).toHaveLength(1);
    await act(async () => {
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: "srv-turn-1",
        reason: "connection_dropped",
        model: "same",
      });
    });
    expect(result.current.turns[0]).toMatchObject({ responseText: "", streamedChars: 0 });
    expect(result.current.turns[0].heldChunks).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(chunk("Again", 0));
    });
    expect(result.current.turns[0].responseText).toBe("Again");
  });

  it("a turn this client started streams as before, and frames without an offset still render", async () => {
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.setInputText("hi");
    });
    await act(async () => {
      result.current.handleSend();
    });
    const turnId = result.current.turns[0].id;
    expect(result.current.turns[0].attached).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(chunk("ab", 0, turnId));
      // A chunk that does not continue the text is not taken by a turn that is not followed.
      ws.triggerFrame(chunk("zz", 50, turnId));
      ws.triggerFrame(chunk("cd", 2, turnId));
      // An older server sends no offset.
      ws.triggerFrame(chunk("ef", undefined, turnId));
      // A snapshot is for followed turns only.
      ws.triggerFrame({ ...turnState("SOMETHING ELSE"), turn_id: turnId });
    });
    expect(result.current.turns[0].responseText).toBe("abcdef");
    expect(result.current.turns[0].heldChunks).toBeUndefined();
  });

  it("a Continue that is answering shows its text so far joined to the answer it continues", async () => {
    conversationMessages = [
      msg({ sequence: 1, role: "user", id: "msg-1" }),
      msg({
        sequence: 2,
        role: "assistant",
        id: "msg-2",
        content: "The first half",
        cut_off: true,
        cut_off_reason: "length",
      } as never),
    ];
    const { result, ws } = await bootHook("conv-1");
    await act(async () => {
      result.current.hydrateTurns(conversationMessages, {
        status: "running",
        wait_reason: null,
        turn_id: "srv-turn-2",
        user_message_id: null,
      } as never);
    });
    expect(result.current.turns[0].continuing).toEqual({ base: "The first half" });
    await act(async () => {
      ws.triggerFrame({
        ...turnState("and the second"),
        turn_id: "srv-turn-2",
        user_message_id: null,
      });
    });
    expect(result.current.turns[0].responseText).toBe("The first half and the second");
    await act(async () => {
      ws.triggerFrame(chunk(" part", 14, "srv-turn-2"));
    });
    expect(result.current.turns[0].responseText).toBe("The first half and the second part");
  });
});
