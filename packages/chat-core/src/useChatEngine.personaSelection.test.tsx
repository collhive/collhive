/**
 * Sociable tests for useChatEngine — persona selection on the first turn.
 *
 * Verifies the real hook, through the real `connectChat`/`send()` wire
 * protocol (only WebSocket + fetch are faked):
 *   1. handleSend() with a pending persona selection includes persona_ids
 *      on the first turn's outgoing frame.
 *   2. Once `conversation_created` arrives, the selection is cleared — a
 *      SUBSEQUENT send (now carrying a real conversation_id) must NOT
 *      resend persona_ids.
 *   3. No selection at all -> no persona_ids field on the outgoing frame
 *      (the engine does not invent a selection; the
 *      server refuses such a frame with `persona_required`, and the UI
 *      keeps the send disabled until a persona is picked).
 *   4. A `persona_required` error frame (no selection on a
 *      first frame, or every persona of an existing conversation since
 *      disconnected) surfaces on the turn like any other error.
 *
 * Reuses the same harness as useChatEngine.userImages.test.tsx.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket
// ---------------------------------------------------------------------------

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
    try {
      const frame = JSON.parse(data);
      // The bearer token's first frame is the transport's, not a chat frame.
      if (frame.type !== "auth") this.sentFrames.push(frame);
    } catch {
      // ignore malformed
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter / fetch fakes
// ---------------------------------------------------------------------------

function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            detailed_view_mode: "default_off",
            app_display_name: "CollHive",
            welcome_message: null,
            support_email: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: "user-1",
            email: "user@example.com",
            display_name: "Test User",
            role: "user",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, ws };
}

/**
 * Mirrors ChatScreen.tsx's own controlled-conversationId wiring: a
 * conversationId prop fed back from `onConversationCreated`, exactly what
 * makes the SECOND turn's outgoing frame actually carry the real
 * conversation_id. `useChatEngine` itself never tracks this across renders
 * on its own (that's deliberately the caller's job — see ChatScreen.tsx) so
 * a test asserting the full round-trip has to provide it, same as the real
 * app does.
 */
function useControlledChatEngine(onSignOut: () => void) {
  const [conversationId, setConversationId] = useState<string | null>(null);
  return useChatEngine(onSignOut, {
    conversationId,
    onConversationCreated: setConversationId,
  });
}

async function bootControlledHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useControlledChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, ws };
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("useChatEngine — persona selection on the first turn", () => {
  it("handleSend() includes persona_ids on the first-turn outgoing frame", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a", "persona-b"]);
      result.current.setInputText("hello");
    });

    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toEqual(["persona-a", "persona-b"]);
    expect(ws.sentFrames[0].conversation_id).toBeUndefined();
  });

  it("handleSend() omits persona_ids entirely when nothing is selected (the server then answers persona_required)", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });

    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toBeUndefined();
  });

  it("clears the pending selection once conversation_created arrives, so a later send never resends it", async () => {
    const { result, ws } = await bootControlledHook(makeAdapter());

    await act(async () => {
      result.current.setSelectedPersonaIds(["persona-a"]);
      result.current.setInputText("first message");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toEqual(["persona-a"]);

    // Server creates the conversation and commits the selection server-side,
    // then completes the turn (so `pending` clears and a second send is
    // allowed).
    await act(async () => {
      ws.triggerFrame({ type: "conversation_created", conversation_id: "conv-123" });
    });
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "hi there" });
    });

    await waitFor(() => expect(result.current.selectedPersonaIds).toEqual([]));
    await waitFor(() => expect(result.current.pending).toBe(false));

    // A second send now carries the real conversation_id — persona_ids must
    // not reappear, even though the hook's own state was cleared (belt and
    // braces: the server would ignore it anyway, per chat.ts's own guard).
    await act(async () => {
      result.current.setInputText("second message");
    });
    await act(async () => {
      result.current.handleSend();
    });

    // (The engine also watches the conversation that was just created - .)
    const prompts = () => ws.sentFrames.filter((f) => f.type !== "watch" && f.type !== "unwatch");
    await waitFor(() => expect(prompts()).toHaveLength(2));
    expect(prompts()[1].conversation_id).toBe("conv-123");
    expect(prompts()[1].persona_ids).toBeUndefined();
  });

  it("surfaces a persona_required error frame on the turn, like any other error", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.setInputText("hello");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));

    await act(async () => {
      ws.triggerFrame({
        type: "error",
        code: "persona_required",
        detail: "Choose a persona to start a conversation.",
      });
    });

    await waitFor(() => expect(result.current.turns[0]?.status).toBe("error"));
    expect(result.current.turns[0]?.errorDetail).toBe("Choose a persona to start a conversation.");
    expect(result.current.pending).toBe(false);
  });
});
