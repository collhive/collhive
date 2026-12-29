/**
 * The `ask_user` tool's question: a `user_choice_prompt` frame puts
 * the card on the (paused) turn, `answerUserChoice` sends the `user_choice_reply`
 * (with the prompt's `request_id`) and collapses the card to what was chosen,
 * Skip sends `declined`, the stored questions of the `response` frame replace the
 * local ones, a reload brings the card back from `active_turn.choice` and the
 * collapsed ones from `MessageOut.user_choices`.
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
    type: "user_choice_prompt",
    request_id: "req-1",
    turn_id: turnId,
    question: "Which contract should I update?",
    options: [
      { label: "Contract A", description: "Signed in March" },
      { label: "Contract B", description: null },
    ],
    multiple: false,
    allow_other: true,
    ...extra,
  };
}

const PROMPT_STATE = {
  requestId: "req-1",
  question: "Which contract should I update?",
  options: [
    { label: "Contract A", description: "Signed in March" },
    { label: "Contract B", description: null },
  ],
  multiple: false,
  allowOther: true,
};

describe("useChatEngine — user_choice_prompt", () => {
  it("puts the card on the turn and marks it paused for the answer", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    expect(result.current.turns[0].userChoicePrompt).toEqual(PROMPT_STATE);
    expect(result.current.turns[0].pausedFor).toBe("user_choice");
    expect(result.current.turns[0].status).toBe("pending");
  });

  it("submits the choice, collapses the card and keeps the turn going", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: ["Contract A"], otherText: "  " });
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "user_choice_reply",
      request_id: "req-1",
      turn_id: turnId,
      conversation_id: "conv-1",
      answer: ["Contract A"],
      other_text: null,
      declined: false,
    });
    const turn = result.current.turns[0];
    expect(turn.userChoicePrompt).toBeUndefined();
    expect(turn.pausedFor).toBeUndefined();
    expect(turn.status).toBe("pending");
    expect(turn.userChoices).toEqual([
      {
        question: "Which contract should I update?",
        options: PROMPT_STATE.options,
        multiple: false,
        allowOther: true,
        outcome: "answered",
        answer: ["Contract A"],
        otherText: null,
        pendingRequestId: "req-1",
      },
    ]);
    // Answering twice sends nothing more.
    const sentBefore = ws.sentFrames.length;
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: ["Contract B"] });
    });
    expect(ws.sentFrames.length).toBe(sentBefore);
  });

  it("sends the Other text, trimmed", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: [], otherText: "  the old one " });
    });
    const reply = ws.sentFrames[ws.sentFrames.length - 1];
    expect(reply.answer).toEqual([]);
    expect(reply.other_text).toBe("the old one");
    expect(result.current.turns[0].userChoices?.[0].otherText).toBe("the old one");
  });

  it("Skip sends declined and collapses to a skipped card", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { declined: true, answer: ["Contract A"] });
    });
    const reply = ws.sentFrames[ws.sentFrames.length - 1];
    expect(reply).toMatchObject({ type: "user_choice_reply", declined: true, answer: [] });
    expect(result.current.turns[0].userChoices?.[0]).toMatchObject({
      outcome: "skipped",
      answer: [],
    });
  });

  it("keeps the card until it is answered - the turn is paused, nothing times out here", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result, ws, turnId } = await bootAndSend();
      await act(async () => {
        ws.triggerFrame(prompt(turnId));
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
      });
      expect(result.current.turns[0].userChoicePrompt).toBeDefined();
      expect(ws.sentFrames.some((f) => f.type === "user_choice_reply")).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops the card when the turn ends, and the response's stored questions replace the local ones", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: ["Contract A"] });
    });
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: "Updated Contract A.",
        user_choices: [
          {
            question: "Which contract should I update?",
            options: [{ label: "Contract A", description: "Signed in March" }],
            multiple: false,
            allow_other: true,
            outcome: "answered",
            answer: ["Contract A"],
            other_text: null,
          },
        ],
      });
    });
    const turn = result.current.turns[0];
    expect(turn.status).toBe("done");
    expect(turn.userChoicePrompt).toBeUndefined();
    expect(turn.userChoices).toHaveLength(1);
    expect(turn.userChoices?.[0].options[0]).toEqual({
      label: "Contract A",
      description: "Signed in March",
    });
  });

  it("drops an unanswered card when the turn is stopped", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      ws.triggerFrame({ type: "error", turn_id: turnId, code: "stopped", detail: "Stopped." });
    });
    expect(result.current.turns[0].userChoicePrompt).toBeUndefined();
    expect(result.current.turns[0].status).toBe("error");
  });

  it("drops the optimistic 'You chose' when the question is announced again (another device won)", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: ["Contract A"] });
    });
    expect(result.current.turns[0].userChoices).toHaveLength(1);
    // The server still holds the question (this answer was refused): the card is open again.
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    expect(result.current.turns[0].userChoices).toBeUndefined();
    expect(result.current.turns[0].userChoicePrompt).toBeDefined();
  });

  it("keeps an answered question's line when the turn runs on", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { declined: true });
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
    expect(result.current.turns[0].userChoices).toHaveLength(1);
  });

  it("a turn that asks twice keeps Q1's line while Q2's card is open", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { answer: ["Contract A"] });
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
    // The resumed run asks again: paused state first, then the new question.
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: "conv-1",
        status: "paused",
        wait_reason: "user_choice",
        turn_id: turnId,
      });
      ws.triggerFrame(prompt(turnId, { request_id: "req-2", question: "Which year?" }));
    });
    const turn = result.current.turns[0];
    expect(turn.userChoicePrompt?.question).toBe("Which year?");
    expect(turn.userChoices).toHaveLength(1);
    expect(turn.userChoices?.[0]).toMatchObject({ outcome: "answered", answer: ["Contract A"] });
  });

  it("ignores a card for another turn", async () => {
    const { result, ws } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt("some-older-turn"));
    });
    expect(result.current.turns[0].userChoicePrompt).toBeUndefined();
  });

  it("a turn_state that is no longer paused for the question clears the card", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId));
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
    expect(result.current.turns[0].userChoicePrompt).toBeUndefined();
    expect(result.current.turns[0].pausedFor).toBeUndefined();
  });
});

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

function stored(extra: Record<string, unknown>) {
  return {
    id: "msg-x",
    sequence: 1,
    role: "user",
    content: "update the contract",
    created_at: "2026-10-29T10:00:00Z",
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
          wait_reason: "user_choice",
          turn_id: "srv-turn-1",
          user_message_id: "msg-1",
          question: null,
          choice: {
            request_id: "claim-1",
            question: "Which one?",
            options: [{ label: "A", description: "first" }, { label: "B" }],
            multiple: true,
            allow_other: false,
          },
        } as never
      );
    });
    expect(result.current.turns[0]).toMatchObject({
      id: "srv-turn-1",
      status: "pending",
      pausedFor: "user_choice",
      attached: true,
      userChoicePrompt: {
        requestId: "claim-1",
        question: "Which one?",
        options: [
          { label: "A", description: "first" },
          { label: "B", description: null },
        ],
        multiple: true,
        allowOther: false,
      },
    });
    expect(result.current.canStop).toBe(true);
    await act(async () => {
      result.current.answerUserChoice("srv-turn-1", { answer: ["A", "B"] });
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toMatchObject({
      type: "user_choice_reply",
      request_id: "claim-1",
      turn_id: "srv-turn-1",
      answer: ["A", "B"],
    });
  });

  it("collapses the answered cards stored with the answer message", async () => {
    const { result } = await bootHook();
    await act(async () => {
      result.current.hydrateTurns([
        stored({ id: "msg-1" }),
        stored({
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "Updated Contract B.",
          user_choices: [
            {
              question: "Which contract?",
              options: [{ label: "Contract B", description: null }],
              multiple: false,
              allow_other: true,
              outcome: "answered",
              answer: ["Contract B"],
              other_text: null,
            },
            {
              question: "Notify the owner?",
              options: [{ label: "Yes" }, { label: "No" }],
              multiple: false,
              allow_other: false,
              outcome: "expired",
              answer: [],
              other_text: null,
            },
          ],
        }),
      ] as never);
    });
    const turn = result.current.turns[0];
    expect(turn.status).toBe("done");
    expect(turn.responseText).toBe("Updated Contract B.");
    expect(turn.userChoices?.map((c) => [c.outcome, c.answer])).toEqual([
      ["answered", ["Contract B"]],
      ["expired", []],
    ]);
  });
});

describe("useChatEngine — a secret question", () => {
  const SECRET = { label: "Password", tool: "Workspace · type", origin: "https://example.com" };

  it("puts the secret card on the turn and sends the typed value once, never keeping it", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId, { options: [], allow_other: false, secret: SECRET }));
    });
    expect(result.current.turns[0].userChoicePrompt?.secret).toEqual(SECRET);
    await act(async () => {
      result.current.answerUserChoice(turnId, { secretValue: "hunter2" });
    });
    expect(ws.sentFrames[ws.sentFrames.length - 1]).toEqual({
      type: "user_choice_reply",
      request_id: "req-1",
      turn_id: turnId,
      conversation_id: "conv-1",
      answer: [],
      other_text: null,
      declined: false,
      secret_value: "hunter2",
    });
    const turn = result.current.turns[0];
    expect(turn.userChoices?.[0].secret).toEqual(SECRET);
    // The value is in no state of the engine.
    expect(JSON.stringify(result.current.turns)).not.toContain("hunter2");
  });

  it("Skip sends no value", async () => {
    const { result, ws, turnId } = await bootAndSend();
    await act(async () => {
      ws.triggerFrame(prompt(turnId, { options: [], allow_other: false, secret: SECRET }));
    });
    await act(async () => {
      result.current.answerUserChoice(turnId, { declined: true });
    });
    const sent = ws.sentFrames[ws.sentFrames.length - 1];
    expect(sent.declined).toBe(true);
    expect("secret_value" in sent).toBe(false);
  });
});
