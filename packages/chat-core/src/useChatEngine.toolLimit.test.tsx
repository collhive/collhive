/**
 * The soft tool-call limit's pause: a `tool_limit_prompt` frame
 * puts the "Continue?" prompt on the turn, `answerToolLimitPrompt` sends the
 * `tool_limit_reply` (with the prompt's `request_id`) and drops it, and the
 * prompt also goes when the turn ends (it has no time limit).
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the
 * WebSocket transport and `fetch` are faked.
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

function prompt(turnId: string, extra: Record<string, unknown> = {}) {
  return {
    type: "tool_limit_prompt",
    request_id: "req-1",
    turn_id: turnId,
    calls_made: 4,
    soft_limit: 4,
    hard_limit: 10,
    ...extra,
  };
}

describe("useChatEngine — tool_limit_prompt", () => {
  it("keeps a null hard_limit (no hard limit) as null — never 0", async () => {
    const { result, ws, turnId } = await bootAndSend();

    await act(async () => {
      ws.triggerFrame(prompt(turnId, { hard_limit: null }));
    });
    expect(result.current.turns[0].toolLimitPrompt).toEqual({
      requestId: "req-1",
      callsMade: 4,
      softLimit: 4,
      hardLimit: null,
    });
  });

  it("shows the prompt on the turn and answers Continue with a tool_limit_reply", async () => {
    const { result, ws, turnId } = await bootAndSend();

    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    expect(result.current.turns[0].toolLimitPrompt).toEqual({
      requestId: "req-1",
      callsMade: 4,
      softLimit: 4,
      hardLimit: 10,
    });
    expect(result.current.turns[0].status).toBe("pending");

    await act(async () => {
      result.current.answerToolLimitPrompt(turnId, true);
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "tool_limit_reply",
      request_id: "req-1",
      turn_id: turnId,
      conversation_id: "conv-1",
      continue: true,
    });
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
    // The turn goes on; answering twice sends nothing more.
    expect(result.current.turns[0].status).toBe("pending");
    const sentBefore = ws.sentFrames.length;
    await act(async () => {
      result.current.answerToolLimitPrompt(turnId, false);
    });
    expect(ws.sentFrames.length).toBe(sentBefore);
  });

  it("answers Stop here with continue: false", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerToolLimitPrompt(turnId, false);
    });
    const reply = ws.sentFrames[ws.sentFrames.length - 1];
    expect(reply.type).toBe("tool_limit_reply");
    expect(reply.continue).toBe(false);
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
  });

  it("keeps the question until it is answered - there is no time limit", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result, ws, turnId } = await bootAndSend();
      await act(async () => {
        ws.triggerFrame(prompt(turnId));
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
      });
      expect(result.current.turns[0].toolLimitPrompt).toBeDefined();
      expect(result.current.turns[0].pausedFor).toBe("tool_limit");
      expect(ws.sentFrames.some((f) => f.type === "tool_limit_reply")).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops the prompt when the turn ends", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: turnId, content: "Here is what I found." });
    });
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
    expect(result.current.turns[0].status).toBe("done");
  });

  it("ignores a prompt for another turn", async () => {
    const { result, ws } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt("some-older-turn"));
    });
    expect(result.current.turns[0].toolLimitPrompt).toBeUndefined();
  });
});
