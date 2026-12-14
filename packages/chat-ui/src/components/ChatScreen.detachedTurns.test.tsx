/**
 * Detached turns in the shared chat screen (web and desktop): a
 * reloaded conversation whose turn the server still runs shows "Working…" or
 * "Waiting to start…" and follows it live; Stop takes Send's place while a
 * turn runs; a stopped answer shows "You stopped this answer" with Continue and
 * Retry; a turn stopped between tool calls is a quiet note with Retry (and
 * Continue). Drives the real ChatScreen -> useChatSession -> useChatEngine ->
 * MessageBubble path; only the WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly url: string;
  readonly sent: Record<string, unknown>[] = [];
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

const CONV_ID = "conv-1";

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  isError = false,
  retry: {
    allowed: boolean;
    running?: boolean;
    wrote_tools: string[] | null;
    can_continue?: boolean;
    last_error_code?: string;
  } | null = null
) {
  return {
    retry,
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: isError,
    is_clarification: false,
    images: [],
    automation_run_id: null,
  };
}

// Two failed prompts: only the second — the latest turn — offers Retry, as
// the server decides (`retry` on the latest user message).
function messages(wroteTools: string[] | null, canContinue = true) {
  return [
    message(1, "user", "first question", false, {
      allowed: false,
      wrote_tools: [],
      can_continue: true,
    }),
    message(2, "assistant", "The AI model is temporarily unavailable.", true),
    message(3, "user", "second question", false, {
      allowed: true,
      wrote_tools: wroteTools,
      can_continue: canContinue,
    }),
    message(4, "assistant", "The AI model is temporarily unavailable again.", true),
  ];
}
let MESSAGES = messages([]);
let ACTIVE_TURN: Record<string, unknown> | null = null;

function makeFakeFetch() {
  return vi.fn().mockImplementation((url: string) => {
    const json = (body: unknown) =>
      Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    if (url.includes("/api/tenant/config")) {
      return json({
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      });
    }
    if (url.includes("/api/me")) {
      return json({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" });
    }
    if (url.includes(`/api/conversations/${CONV_ID}`)) {
      return json({
        id: CONV_ID,
        created_at: "2026-10-06T10:00:00Z",
        last_message_at: "2026-10-06T10:00:00Z",
        message_count: MESSAGES.length,
        title: "Billing",
        personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        is_monitoring: false,
        messages: MESSAGES,
        active_turn: ACTIVE_TURN,
      });
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return json([
        {
          id: CONV_ID,
          created_at: "2026-10-06T10:00:00Z",
          last_message_at: "2026-10-06T10:00:00Z",
          message_count: MESSAGES.length,
          title: "Billing",
          pinned: false,
          personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        },
      ]);
    }
    if (
      url.includes("/api/skills") ||
      url.includes("/api/personas") ||
      url.includes("/api/automations")
    ) {
      return json([]);
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  MESSAGES = messages([]);
  ACTIVE_TURN = null;
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

function promptOnly() {
  return [
    message(1, "user", "write me a long report", false, {
      allowed: false,
      running: true,
      wrote_tools: [],
      turn_status: "running",
    } as never),
  ];
}

async function renderOpen(waitForText: string) {
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={makeAdapter()}>{children}</PlatformAdapterProvider>;
  }
  render(
    <Wrapper>
      <ChatScreen onSignOut={vi.fn()} />
    </Wrapper>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitForText)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

describe("ChatScreen — a turn the server runs", () => {
  it("a reload mid-turn shows Working…, Stop instead of Send, and follows the live frames", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "running",
      wait_reason: null,
      turn_id: "srv-turn-1",
      user_message_id: "m-1",
    };
    const ws = await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByText(/is working…/)).toBeTruthy());
    // The socket watches the open conversation.
    expect(ws.sent).toContainEqual({ type: "watch", conversation_id: CONV_ID });
    // Stop replaces Send; nothing can be sent while the turn runs.
    expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "Chapter one" });
    });
    expect(screen.getByText("Chapter one")).toBeTruthy();
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: "srv-turn-1",
        content: "Chapter one is done.",
        message_id: "m-2",
        user_message_id: "m-1",
      });
    });
    expect(screen.getByText("Chapter one is done.")).toBeTruthy();
    // Back to Send.
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    expect(screen.getByRole("button", { name: "Send" })).toBeTruthy();
  });

  it("a queued turn says Waiting to start…, and the other-conversations wording for the user limit", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "queued",
      wait_reason: "capacity",
      turn_id: "srv-turn-1",
      user_message_id: "m-1",
    };
    const ws = await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByTestId("waiting-to-start")).toBeTruthy());
    expect(screen.getByTestId("waiting-to-start").textContent).toBe("Waiting to start…");
    expect(screen.queryByText(/is working…/)).toBeNull();

    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: CONV_ID,
        status: "queued",
        wait_reason: "user_limit",
        turn_id: "srv-turn-1",
      });
    });
    expect(screen.getByTestId("waiting-to-start").textContent).toBe(
      "Waiting for your other conversations to finish"
    );
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: CONV_ID,
        status: "running",
        turn_id: "srv-turn-1",
        text: "",
      });
    });
    expect(screen.queryByTestId("waiting-to-start")).toBeNull();
    expect(screen.getByText(/is working…/)).toBeTruthy();
  });

  it("with no chat runner alive the turn says the server has to start it, and stays queued (never refused)", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "queued",
      wait_reason: "no_runner",
      turn_id: null,
      user_message_id: "m-1",
    };
    const ws = await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByTestId("waiting-to-start")).toBeTruthy());
    expect(screen.getByTestId("waiting-to-start").textContent).toBe(
      "Waiting for the server to start your turn"
    );
    // Still Stop (it leaves the queue), no error.
    expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    // A runner returns and starts it.
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: CONV_ID,
        status: "running",
        turn_id: "srv-turn-1",
        text: "",
      });
    });
    expect(screen.queryByTestId("waiting-to-start")).toBeNull();
    expect(screen.getByText(/is working…/)).toBeTruthy();
  });

  it("Stop sends the stop frame for the open conversation", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "running",
      wait_reason: null,
      turn_id: "srv-turn-1",
      user_message_id: "m-1",
    };
    const ws = await renderOpen("write me a long report");
    const stop = await screen.findByRole("button", { name: "Stop" });
    await userEvent.click(stop);
    expect(ws.sent).toContainEqual({ type: "stop", conversation_id: CONV_ID });
  });
});

describe("ChatScreen — a paused turn", () => {
  it("keeps Send beside Stop while the only turn is paused, and a message goes out", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "paused",
      wait_reason: "desktop",
      turn_id: "srv-turn-1",
      user_message_id: "m-1",
      question: null,
    };
    const ws = await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByTestId("needs-desktop")).toBeTruthy());
    expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Send" })).toBeTruthy();
    const box = screen.getByRole("textbox");
    await userEvent.type(box, "never mind, do this instead");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    const sent = ws.sent.filter((f) => "message" in f);
    expect(sent[sent.length - 1]).toMatchObject({
      message: "never mind, do this instead",
      conversation_id: CONV_ID,
    });
    // The paused turn is shown stopped, the new one runs.
    expect(screen.queryByTestId("needs-desktop")).toBeNull();
    expect(screen.getByText("You stopped this turn.")).toBeTruthy();
  });

  it("a running turn still has Stop only", async () => {
    MESSAGES = promptOnly();
    ACTIVE_TURN = {
      status: "running",
      wait_reason: null,
      turn_id: "srv-turn-1",
      user_message_id: "m-1",
    };
    await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });
});

describe("ChatScreen — what a Stop leaves", () => {
  it("a stopped answer: the text, the stopped note, Continue and Retry", async () => {
    MESSAGES = [
      message(1, "user", "write me a long report", false, {
        allowed: true,
        wrote_tools: [],
      }),
      {
        ...message(2, "assistant", "Chapter one, and the start of"),
        cut_off: true,
        cut_off_reason: "stopped",
      } as never,
    ];
    await renderOpen("Chapter one, and the start of");
    const note = screen.getByTestId("cut-off-note");
    expect(note.textContent).toContain("You stopped this answer");
    expect(note.textContent).not.toContain("cut off");
    expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    // Nothing runs: Send is back.
    expect(screen.getByRole("button", { name: "Send" })).toBeTruthy();
  });

  it("a turn stopped between tool calls: a quiet note, Retry and Continue", async () => {
    MESSAGES = [
      message(1, "user", "tidy the accounts", false, {
        allowed: true,
        wrote_tools: [],
        can_continue: true,
        last_error_code: "stopped",
      }),
      message(2, "assistant", "You stopped this turn.", true),
    ];
    await renderOpen("You stopped this turn.");
    const note = screen.getByTestId("stopped-turn-note");
    expect(note.style.color).toBe("var(--color-text-secondary)");
    expect(screen.getByRole("button", { name: "Continue" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });
});
