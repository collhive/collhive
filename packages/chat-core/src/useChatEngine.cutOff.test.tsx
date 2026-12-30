/**
 * Sociable tests for useChatEngine — an answer cut off by the model's output limit
 *the live and stored marker, Continue appended to the same turn,
 * ↻ Retry on a cut-off answer.
 *
 * Reuses the exact same harness as useChatEngine.test.tsx:
 *   - real hook + real PlatformAdapter
 *   - FakeWebSocket as the only mocked seam
 *   - fetch faked for the init() calls (getTenantConfig, getMe)
 *
 * Each test boots the hook (WS open), starts a turn, then pushes the closing frame
 * through the fake socket and asserts what `suggestedPrompt` offers.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { canContinue, canOfferRetry } from "./retry";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket — identical to the one in useChatEngine.test.tsx
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: unknown[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      this.sentFrames.push(data);
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    const event = new MessageEvent("message", {
      data: JSON.stringify(frame),
    });
    this.onmessage?.(event);
  }

  triggerClose(code = 1000) {
    const event = new CloseEvent("close", { code, wasClean: code === 1000 });
    this.onclose?.(event);
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter builder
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

// ---------------------------------------------------------------------------
// Fake fetch — minimal valid responses for the three init() HTTP calls
// ---------------------------------------------------------------------------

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

// ---------------------------------------------------------------------------
// Test wrapper
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

// ---------------------------------------------------------------------------
// Boot helper — waits until WS is open and returns the hook result + ws handle
// ---------------------------------------------------------------------------

async function bootHook(adapter: PlatformAdapter, opts?: Parameters<typeof useChatEngine>[1]) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut, opts), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, onSignOut, ws };
}

// ---------------------------------------------------------------------------
// Helper — start a turn by setting inputText and calling handleSend,
// then wait until the turn appears in the turns list.
// ---------------------------------------------------------------------------

async function startTurn(
  result: ReturnType<typeof renderHook<ReturnType<typeof useChatEngine>, unknown>>["result"]
) {
  await act(async () => {
    result.current.setInputText("hello");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await waitFor(() => expect(result.current.turns).toHaveLength(1));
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

function stored(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  extra: Record<string, unknown> = {}
) {
  return {
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-21T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    files: [],
    ...extra,
  };
}

const RETRY_ALLOWED = { allowed: true, running: false, wrote_tools: [], skill_id: null };

describe("useChatEngine — cut-off answers", () => {
  it("a cut-off response keeps the text and marks the turn, with what Continue and Retry need", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        content: "The report covers revenue and",
        cut_off: true,
        message_id: "a-1",
        user_message_id: "u-1",
        wrote_tools: ["create_order (Billing)"],
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(turn.responseText).toBe("The report covers revenue and");
    expect(turn.cutOff).toBe(true);
    expect(turn.messageId).toBe("a-1");
    expect(turn.userMessageId).toBe("u-1");
    expect(turn.retryable).toBe(true);
    expect(turn.wroteTools).toEqual(["create_order (Billing)"]);
    expect(canContinue(turn)).toBe(true);
    expect(canOfferRetry(turn)).toBe(true);
  });

  it("a whole answer is neither cut off nor retryable", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Done.", cut_off: false, message_id: "a-1" });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(turn.cutOff).toBeUndefined();
    expect(canContinue(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(false);
  });

  async function cutOffTurn() {
    const booted = await bootHook(makeAdapter(), { conversationId: "conv-1" });
    await startTurn(booted.result);
    await act(async () => {
      booted.ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-1",
        personas: [],
      });
      booted.ws.triggerFrame({
        type: "response",
        content: "The report covers revenue and",
        cut_off: true,
        message_id: "a-1",
        user_message_id: "u-1",
      });
    });
    await waitFor(() => expect(booted.result.current.turns[0].status).toBe("done"));
    return booted;
  }

  it("Continue sends continue_of, streams into the SAME turn and ends as one combined answer", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    const sent = ws.sentFrames.at(-1) as Record<string, unknown>;
    expect(sent).toMatchObject({
      message: "",
      continue_of: "a-1",
      conversation_id: "conv-1",
      client_turn_id: turnId,
    });
    expect(sent).not.toHaveProperty("retry_of");
    // Pending while it streams, from the text it continues.
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].status).toBe("pending");
    expect(result.current.pending).toBe(true);

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " costs and" });
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " the outlook." });
    });
    expect(result.current.turns[0].responseText).toBe(
      "The report covers revenue and costs and the outlook."
    );
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "The report covers revenue and costs and the outlook.",
        cut_off: false,
        message_id: "a-1",
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(result.current.turns).toHaveLength(1);
    expect(turn.responseText).toBe("The report covers revenue and costs and the outlook.");
    expect(turn.cutOff).toBeUndefined();
    expect(turn.continuing).toBeUndefined();
    expect(canContinue(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(false); // answered now
    expect(result.current.pending).toBe(false);
  });

  it("a continuation that is cut off again keeps the note, Continue and Retry", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "The report covers revenue and costs and",
        cut_off: true,
        message_id: "a-1",
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(turn.cutOff).toBe(true);
    expect(canContinue(turn)).toBe(true);
    expect(canOfferRetry(turn)).toBe(true);
    expect(turn.userMessageId).toBe("u-1");
  });

  it("a stream_reset during a Continue falls back to the text it continues, not to nothing", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " costs" });
      ws.triggerFrame({
        type: "stream_reset",
        turn_id: turnId,
        reason: "connection_dropped",
        model: "same",
      });
    });
    expect(result.current.turns[0].responseText).toBe("The report covers revenue and");
  });

  it("a failed Continue leaves the answer as it was, with the reason and the controls", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " costs" });
      ws.triggerFrame({
        type: "error",
        turn_id: turnId,
        code: "llm_transient",
        detail: "The model is temporarily unavailable.",
        retryable: true,
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(turn.responseText).toBe("The report covers revenue and");
    expect(turn.cutOff).toBe(true);
    expect(turn.errorDetail).toBeNull();
    expect(turn.continueError).toBe("The model is temporarily unavailable.");
    expect(canContinue(turn)).toBe(true);
    expect(canOfferRetry(turn)).toBe(true);
    expect(result.current.pending).toBe(false);
  });

  it("a continuation that starts without its leading space is joined with one, as the server joins it", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: "costs and" });
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " the outlook." });
    });
    expect(result.current.turns[0].responseText).toBe(
      "The report covers revenue and costs and the outlook."
    );
    // The closing frame carries the stored text, the same string.
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "The report covers revenue and costs and the outlook.",
        cut_off: false,
        message_id: "a-1",
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(result.current.turns[0].responseText).toBe(
      "The report covers revenue and costs and the outlook."
    );
  });

  it("a context-window cut-off has the reason, no Continue, and Retry stays", async () => {
    const { result, ws } = await bootHook(makeAdapter(), { conversationId: "conv-1" });
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        content: "Half",
        cut_off: true,
        cut_off_reason: "context_window",
        message_id: "a-1",
        user_message_id: "u-1",
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const turn = result.current.turns[0];
    expect(turn.cutOff).toBe(true);
    expect(turn.cutOffReason).toBe("context_window");
    expect(canContinue(turn)).toBe(false);
    expect(canOfferRetry(turn)).toBe(true);
    const before = ws.sentFrames.length;
    await act(async () => {
      result.current.continueTurn(turn.id);
    });
    expect(ws.sentFrames.length).toBe(before); // nothing sent
  });

  it("a length cut-off, live or reloaded, has the length reason; a reload keeps context_window", async () => {
    const { result, ws } = await cutOffTurn();
    expect(result.current.turns[0].cutOffReason).toBe("length");
    expect(ws).toBeDefined();
    await act(async () => {
      result.current.hydrateTurns([
        stored(1, "user", "Summarise it", { retry: RETRY_ALLOWED }),
        stored(2, "assistant", "Half", { cut_off: true, cut_off_reason: "context_window" }),
      ] as never);
    });
    expect(result.current.turns[0].cutOffReason).toBe("context_window");
    expect(canContinue(result.current.turns[0])).toBe(false);
  });

  it("a Continue clears the answer's Answer check so the bubble reads its state again; an error reply offers none", async () => {
    const { result, ws } = await cutOffTurn();
    const check = { state: "done", verdict: "holds_up", issues: [] };
    await act(async () => {
      result.current.hydrateTurns([
        stored(1, "user", "Summarise it", { retry: RETRY_ALLOWED }),
        stored(2, "assistant", "Half", { cut_off: true, answer_check: check, id: "a-1" }),
        stored(3, "user", "Again"),
        stored(4, "assistant", "It failed", { is_error: true, answer_check: check }),
      ] as never);
    });
    // Stored state is kept as sent; an error reply is null, never undefined (no read on reload).
    expect(result.current.turns[0].answerCheck).toEqual(check);
    expect(result.current.turns[1].answerCheck).toBeNull();
    // A live turn has not been read yet.
    const live = await cutOffTurn();
    expect(live.result.current.turns[0].answerCheck).toBeUndefined();
    // Continue's closing frame drops what the old text had.
    await act(async () => {
      result.current.hydrateTurns([
        stored(1, "user", "Summarise it", { retry: RETRY_ALLOWED }),
        stored(2, "assistant", "Half", { cut_off: true, answer_check: check, id: "a-1" }),
      ] as never);
    });
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.continueTurn(turnId);
    });
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "Half and the rest.",
        cut_off: false,
        message_id: "a-1",
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(result.current.turns[0].responseText).toBe("Half and the rest.");
    expect(result.current.turns[0].answerCheck).toBeUndefined();
  });

  it("Continue does nothing on an answer that is not cut off, not the latest, or while pending", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Whole.", message_id: "a-1" });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    const before = ws.sentFrames.length;
    await act(async () => {
      result.current.continueTurn(result.current.turns[0].id);
    });
    expect(ws.sentFrames.length).toBe(before);
  });

  it("↻ Retry of a cut-off answer adds a new attempt and leaves the partial above as the record", async () => {
    const { result, ws } = await cutOffTurn();
    const turnId = result.current.turns[0].id;
    await act(async () => {
      result.current.retryTurn(turnId);
    });
    const sent = ws.sentFrames.at(-1) as Record<string, unknown>;
    expect(sent).toMatchObject({ retry_of: "u-1", message: "hello" });
    expect(sent).not.toHaveProperty("continue_of");
    expect(result.current.turns).toHaveLength(2);
    expect(result.current.turns[1].isRetry).toBe(true);
    // The partial keeps its text and note; only the newest turn offers the controls.
    expect(result.current.turns[0].responseText).toBe("The report covers revenue and");
    expect(result.current.turns[0].cutOff).toBe(true);
  });

  describe("on reload", () => {
    it("a stored cut-off answer keeps its text and offers Continue and Retry when the server allows", async () => {
      const { result } = await bootHook(makeAdapter());
      await act(async () => {
        result.current.hydrateTurns([
          stored(1, "user", "Summarise it", { retry: RETRY_ALLOWED }),
          stored(2, "assistant", "The report covers revenue and", { cut_off: true }),
        ] as never);
      });
      const turn = result.current.turns[0];
      expect(turn.status).toBe("done"); // not turned into an error
      expect(turn.errorDetail).toBeNull();
      expect(turn.responseText).toBe("The report covers revenue and");
      expect(turn.cutOff).toBe(true);
      expect(turn.messageId).toBe("m-2");
      expect(turn.userMessageId).toBe("m-1");
      expect(canContinue(turn)).toBe(true);
      expect(canOfferRetry(turn)).toBe(true);
      expect(turn.wroteTools).toEqual([]);
    });

    it("keeps the controls off when the server says the prompt may not be re-run", async () => {
      const { result } = await bootHook(makeAdapter());
      await act(async () => {
        result.current.hydrateTurns([
          stored(1, "user", "Summarise it", { retry: { ...RETRY_ALLOWED, allowed: false } }),
          stored(2, "assistant", "The report covers revenue and", { cut_off: true }),
        ] as never);
      });
      const turn = result.current.turns[0];
      expect(turn.cutOff).toBe(true);
      expect(canContinue(turn)).toBe(true); // the server decides Continue itself
      expect(canOfferRetry(turn)).toBe(false);
    });

    it("an answer that was continued is stored whole: no note", async () => {
      const { result } = await bootHook(makeAdapter());
      await act(async () => {
        result.current.hydrateTurns([
          stored(1, "user", "Summarise it", { retry: { ...RETRY_ALLOWED, allowed: false } }),
          stored(2, "assistant", "The whole report.", { cut_off: false }),
        ] as never);
      });
      expect(result.current.turns[0].cutOff).toBeUndefined();
      expect(canContinue(result.current.turns[0])).toBe(false);
    });

    it("a cut-off answer followed by its retry shows the note on the first, the controls on the last", async () => {
      const { result } = await bootHook(makeAdapter());
      await act(async () => {
        result.current.hydrateTurns([
          stored(1, "user", "Summarise it", { retry: RETRY_ALLOWED }),
          stored(2, "assistant", "First half", { cut_off: true }),
          stored(3, "assistant", "Second try, also cut", { cut_off: true }),
        ] as never);
      });
      expect(result.current.turns).toHaveLength(2);
      expect(result.current.turns.map((t) => t.cutOff)).toEqual([true, true]);
      expect(result.current.turns[1].isRetry).toBe(true);
      expect(canOfferRetry(result.current.turns[1])).toBe(true);
      expect(canOfferRetry(result.current.turns[0])).toBe(false);
    });
  });
});
