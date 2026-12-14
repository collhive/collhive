/**
 * A turn running elsewhere ("last seen alive") in the
 * headless engine: the state built from the conversation read.
 *
 * The 30-second poll of such a turn is gone - a turn on
 * another device, tab or process is followed live over the server's bus, and
 * the stored state tells the story at a reload. What stays is one catch-up:
 * the open conversation is read again when the app regains focus (a phone
 * returning from the background has had its socket suspended) - never over a
 * turn this client streams.
 *
 * Sociable: the real `useChatEngine` with a real adapter; only the
 * WebSocket transport, `fetch` and time are faked.
 */

import type { MessageOut } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { HEARTBEAT_STALE_MS, lastSeenAliveNote } from "./lastSeenAlive";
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

function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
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
    ...overrides,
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

async function bootHook(conversationId?: string, adapter: PlatformAdapter = makeAdapter()) {
  const { result, unmount } = renderHook(() => useChatEngine(vi.fn(), { conversationId }), {
    wrapper: wrapper(adapter),
  });
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  return { result, unmount, ws: FakeWebSocket.lastInstance as FakeWebSocket };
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

const RUNNING = { allowed: false, running: true, wrote_tools: null };
const STOPPED = { allowed: true, running: false, wrote_tools: null };

function pending(retry: MessageOut["retry"]): MessageOut[] {
  return [
    msg({ sequence: 1, role: "user", content: "old question" }),
    msg({ sequence: 2, role: "assistant", content: "old answer" }),
    msg({ sequence: 3, role: "user", content: "long question", retry }),
  ];
}

describe("buildHydratedTurns — a turn running elsewhere", () => {
  it("still running: the server's age, no Retry, no 'no answer'", () => {
    const turns = buildHydratedTurns(pending({ ...RUNNING, heartbeat_age_ms: 20_000 }), 1_000);
    const turn = turns[1];
    expect(turn).toMatchObject({
      status: "done",
      stillRunning: true,
      errorDetail: null,
      lastSeenAlive: { running: true, ageMs: 20_000, readAt: 1_000 },
    });
    expect(canOfferRetry(turn)).toBe(false);
    expect(turns.map(canOfferRetry)).toEqual([false, false]);
  });

  it("stopped: Retry, with the age it was last seen alive", () => {
    const turns = buildHydratedTurns(pending({ ...STOPPED, heartbeat_age_ms: 14 * 60_000 }), 1_000);
    const turn = turns[1];
    expect(turn).toMatchObject({
      status: "error",
      retryable: true,
      userMessageId: "m-3",
      lastSeenAlive: { running: false, ageMs: 14 * 60_000, readAt: 1_000 },
    });
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("no heartbeat (a prompt stored before it, or an older server): as before", () => {
    const running = buildHydratedTurns(pending({ allowed: false, running: true }))[1];
    expect(running).toMatchObject({ status: "done", stillRunning: true });
    expect(running.lastSeenAlive).toBeUndefined();
    const unanswered = buildHydratedTurns(pending({ allowed: true, wrote_tools: [] }))[1];
    expect(unanswered).toMatchObject({ status: "error", retryable: true });
    expect(unanswered.lastSeenAlive).toBeUndefined();
  });

  it("the failed attempt's own turn never carries the line (a later attempt gets its own)", () => {
    const [turn] = buildHydratedTurns([
      msg({ sequence: 1, role: "user", retry: { ...STOPPED, heartbeat_age_ms: 5_000 } }),
      msg({ sequence: 2, role: "assistant", is_error: true }),
    ]);
    expect(turn.lastSeenAlive).toBeUndefined();
  });
});

describe("buildHydratedTurns — a ↻ Retry running elsewhere after a failure", () => {
  function failedThen(retry: MessageOut["retry"]): MessageOut[] {
    return [
      msg({ sequence: 1, role: "user", content: "bill them", retry }),
      msg({ sequence: 2, role: "assistant", content: "The model is down.", is_error: true }),
    ];
  }

  it("running: its own attempt turn under the prompt, no Retry anywhere", () => {
    const turns = buildHydratedTurns(failedThen({ ...RUNNING, heartbeat_age_ms: 5_000 }), 1_000);
    expect(turns.map((t) => [t.id, t.status, t.isRetry])).toEqual([
      ["history-1", "error", false],
      ["history-1-attempt", "done", true],
    ]);
    expect(turns[1]).toMatchObject({
      userMessageId: "m-1",
      stillRunning: true,
      lastSeenAlive: { running: true, ageMs: 5_000, readAt: 1_000 },
    });
    expect(turns.map(canOfferRetry)).toEqual([false, false]);
  });

  it("stopped: the attempt turn reads stopped, with Retry", () => {
    const turns = buildHydratedTurns(failedThen({ ...STOPPED, heartbeat_age_ms: 125_000 }));
    expect(turns[1]).toMatchObject({
      id: "history-1-attempt",
      status: "error",
      retryable: true,
      lastSeenAlive: { running: false, ageMs: 125_000 },
    });
    expect(canOfferRetry(turns[1])).toBe(true);
  });

  it("no heartbeat on the latest attempt (it ended): as before, no extra turn", () => {
    const turns = buildHydratedTurns(
      failedThen({ allowed: true, running: false, wrote_tools: [] })
    );
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({ status: "error", retryable: true });
  });
});

describe("lastSeenAliveNote — the copy", () => {
  it("names the state, then the age in the shared duration words", () => {
    expect(lastSeenAliveNote({ running: true, ageMs: 20_000, readAt: 0 }, 20_000)).toEqual({
      text: "Still working on another device or tab — last seen alive 20 s ago",
      announce: "Still working on another device or tab",
      running: true,
    });
    expect(lastSeenAliveNote({ running: false, ageMs: 0, readAt: 0 }, 14 * 60_000)).toEqual({
      text: "This answer stopped — last seen alive 14 min ago",
      announce: "This answer stopped",
      running: false,
    });
  });

  it("reads stopped once the ticking age passes the server's stale bound", () => {
    const alive = { running: true, ageMs: 0, readAt: 0 };
    expect(lastSeenAliveNote(alive, HEARTBEAT_STALE_MS - 1_000)).toMatchObject({
      running: true,
      announce: "Still working on another device or tab",
    });
    expect(lastSeenAliveNote(alive, HEARTBEAT_STALE_MS)).toEqual({
      text: "This answer stopped — last seen alive 2 min ago",
      announce: "This answer stopped",
      running: false,
    });
  });
});

describe("useChatEngine — a turn running elsewhere is followed, not polled", () => {
  async function hydrateRunning(result: Awaited<ReturnType<typeof bootHook>>["result"]) {
    conversationMessages = pending({ ...RUNNING, heartbeat_age_ms: 20_000 });
    await act(async () => {
      result.current.hydrateTurns(conversationMessages);
    });
    expect(result.current.turns[1].lastSeenAlive?.running).toBe(true);
  }

  it("never re-reads on a timer, however long a turn shown as running elsewhere is on screen", async () => {
    const { result } = await bootHook("conv-1");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    await hydrateRunning(result);
    await act(async () => {
      vi.advanceTimersByTime(10 * 60_000);
    });
    expect(conversationFetches).toBe(0);
  });

  it("re-reads the open conversation when the window regains focus", async () => {
    const { result } = await bootHook("conv-1");
    await hydrateRunning(result);
    conversationMessages = [
      ...pending(null),
      msg({ sequence: 4, role: "assistant", content: "the long answer" }),
    ];
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    await waitFor(() => expect(conversationFetches).toBe(1));
    await waitFor(() => expect(result.current.turns[1].responseText).toBe("the long answer"));
    expect(result.current.turns[1].lastSeenAlive).toBeUndefined();
  });

  it("uses the platform's own focus signal when the adapter has one, and lets it go on unmount", async () => {
    const listeners: (() => void)[] = [];
    const unsubscribed = vi.fn();
    const adapter = makeAdapter({
      onAppFocus: (cb) => {
        listeners.push(cb);
        return unsubscribed;
      },
    });
    const { result, unmount } = await bootHook("conv-1", adapter);
    await hydrateRunning(result);
    expect(listeners).toHaveLength(1);
    await act(async () => {
      listeners[0]();
    });
    await waitFor(() => expect(conversationFetches).toBe(1));
    unmount();
    expect(unsubscribed).toHaveBeenCalledTimes(1);
  });

  it("a focus re-read never lands over this client's own consent pause", async () => {
    const { result, ws } = await bootHook(
      "conv-1",
      makeAdapter({ openOAuthPopup: () => new Promise(() => {}) })
    );
    await hydrateRunning(result);
    await act(async () => {
      result.current.setInputText("another question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "Google Calendar",
        reason: "initial",
        authorize_url: "https://oauth.example.com/auth",
        state: "s",
        user_message_id: "m-5",
      });
    });
    const last = () => result.current.turns[result.current.turns.length - 1];
    await waitFor(() => expect(last().status).toBe("needs_consent"));
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(conversationFetches).toBe(0);
    expect(last().status).toBe("needs_consent");
  });

  it("a send drops the older turn's 'last seen alive' (the server describes the latest prompt only)", async () => {
    const { result } = await bootHook("conv-1");
    await hydrateRunning(result);
    await act(async () => {
      result.current.setInputText("another question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(result.current.turns[1].lastSeenAlive).toBeUndefined();
  });

  it("never re-reads over a turn this client streams", async () => {
    const { result, ws } = await bootHook("conv-1");
    await hydrateRunning(result);
    await act(async () => {
      result.current.setInputText("another question");
    });
    await act(async () => {
      result.current.handleSend();
    });
    expect(ws.chatFrames()).toHaveLength(1);
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(conversationFetches).toBe(0);
    expect(result.current.turns[result.current.turns.length - 1].status).toBe("pending");
  });
});
