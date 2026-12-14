/**
 * `environment_status` frames put a "Starting «…»
 * environment…" entry on the turn: `starting` adds it, `ready` removes it,
 * `failed` keeps it as an error note, one entry per environment; a frame for
 * another turn is ignored and the entries go when the turn ends.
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

function status(turnId: string, environment: string, state: string, extra = {}) {
  return {
    type: "environment_status",
    turn_id: turnId,
    environment_id: `id-${environment}`,
    environment,
    state,
    ...extra,
  };
}

describe("useChatEngine — environment_status", () => {
  it("starting adds an entry and ready removes it", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "starting"));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "id-Blender", environment: "Blender", state: "starting" },
    ]);
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "ready"));
    });
    expect(result.current.turns[0].environmentStarts ?? []).toEqual([]);
  });

  it("failed keeps the message as a note and the turn carries on", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "starting"));
      ws.triggerFrame(status(turnId, "Blender", "failed", { message: "No capacity left." }));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "id-Blender", environment: "Blender", state: "failed", message: "No capacity left." },
    ]);
    expect(result.current.turns[0].status).toBe("pending");
  });

  it("keeps one entry per environment, keyed by name", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "starting"));
      ws.triggerFrame(status(turnId, "Python", "starting"));
      ws.triggerFrame(status(turnId, "Blender", "ready"));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "id-Python", environment: "Python", state: "starting" },
    ]);
  });

  it("accumulates: two starting frames leave both entries, in order", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "starting"));
    });
    await act(async () => {
      ws.triggerFrame(status(turnId, "Python", "starting"));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "id-Blender", environment: "Blender", state: "starting" },
      { key: "id-Python", environment: "Python", state: "starting" },
    ]);
  });

  it("keys on the environment id: two environments with one display name stay apart", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Python", "starting", { environment_id: "a" }));
      ws.triggerFrame(status(turnId, "Python", "starting", { environment_id: "b" }));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "a", environment: "Python", state: "starting" },
      { key: "b", environment: "Python", state: "starting" },
    ]);
    await act(async () => {
      ws.triggerFrame(status(turnId, "Python", "ready", { environment_id: "a" }));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "b", environment: "Python", state: "starting" },
    ]);
  });

  it("ignores a frame naming another turn", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(status("some-other-turn", "Blender", "starting"));
    });
    expect(result.current.turns[0].environmentStarts).toBeUndefined();
    await act(async () => {
      ws.triggerFrame(status(turnId, "Blender", "starting"));
      ws.triggerFrame(status("some-other-turn", "Blender", "ready"));
    });
    expect(result.current.turns[0].environmentStarts).toEqual([
      { key: "id-Blender", environment: "Blender", state: "starting" },
    ]);
  });

  it("clears at turn end, on a response and on an error", async () => {
    const first = await bootAndSend();
    await act(async () => {
      first.ws.triggerFrame(status(first.turnId, "Blender", "failed", { message: "Nope." }));
    });
    await act(async () => {
      first.ws.triggerFrame({ type: "response", turn_id: first.turnId, content: "done" });
    });
    expect(first.result.current.turns[0].status).toBe("done");
    expect(first.result.current.turns[0].environmentStarts).toBeUndefined();

    const second = await bootAndSend();
    await act(async () => {
      second.ws.triggerFrame(status(second.turnId, "Blender", "starting"));
    });
    await act(async () => {
      second.ws.triggerFrame({ type: "error", turn_id: second.turnId, detail: "boom" });
    });
    expect(second.result.current.turns[0].status).toBe("error");
    expect(second.result.current.turns[0].environmentStarts).toBeUndefined();
  });
});
