/**
 * A Stop sent for ANOTHER conversation (the Dashboard's Stop) is answered by closing
 * frames of that conversation; they must never end the turn the open conversation is
 * running. Sociable: the real `useChatEngine`; only the WebSocket and `fetch` are faked.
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

async function bootAndSend(conversationId: string | undefined = "conv-1") {
  const { result } = renderHook(
    () => useChatEngine(vi.fn(), conversationId ? { conversationId } : {}),
    {
      wrapper: wrapper(makeAdapter()),
    }
  );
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;
beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: test
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});
afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
});

describe("a Stop of another conversation", () => {
  it("does not end or answer the open conversation's running turn", async () => {
    const { result, ws, turnId } = await bootAndSend();
    const before = result.current.turns.find((t) => t.id === turnId)?.status;
    await act(async () => {
      result.current.stopTurnFor("conv-2");
    });
    expect(ws.sentFrames).toContainEqual({ type: "stop", conversation_id: "conv-2" });
    // What the server stores for conv-2's queued or paused turn.
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        conversation_id: "conv-2",
        code: "stopped",
        detail: "Stopped.",
        retryable: true,
        wrote_tools: [],
        skills_changed: false,
        user_message_id: "msg-of-conv-2",
      });
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-2",
        status: "idle",
        wait_reason: null,
        turn_id: null,
        user_message_id: "msg-of-conv-2",
        text: "",
      });
    });
    const after = result.current.turns.find((t) => t.id === turnId);
    expect(after?.status).toBe(before);
    expect(after?.stopped).toBeUndefined();
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: "Shipped.", offset: 0 });
      ws.triggerFrame({ type: "response", turn_id: turnId, content: "Shipped." });
    });
    const final = result.current.turns.find((t) => t.id === turnId);
    expect(final?.status).toBe("done");
    expect(final?.responseText).toBe("Shipped.");
  });

  it("still ends the open conversation's own turn on its own stopped frame", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        conversation_id: "conv-1",
        turn_id: turnId,
        code: "stopped",
        detail: "Stopped.",
        retryable: true,
      });
    });
    expect(result.current.turns.find((t) => t.id === turnId)?.status).toBe("error");
  });

  it("also holds for a new chat whose conversation_created has not arrived yet", async () => {
    const { result, ws, turnId } = await bootAndSend(undefined);
    await act(async () => {
      result.current.stopTurnFor("conv-2");
      ws.triggerFrame({
        type: "error",
        conversation_id: "conv-2",
        code: "stopped",
        detail: "Stopped.",
        retryable: true,
      });
    });
    expect(result.current.turns.find((t) => t.id === turnId)?.status).not.toBe("error");
    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: turnId, content: "Shipped." });
    });
    expect(result.current.turns.find((t) => t.id === turnId)?.status).toBe("done");
  });
});
