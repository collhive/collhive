/**
 * The compact bubble's running line and the turn's own dot in the
 * shared chat screen: the line follows the server's `progress` frames (and a
 * reload's `turn_state`), gives way to the answer text, and the activity dot is
 * on the conversation's LATEST turn only — Working while it runs, its outcome
 * after. Drives the real ChatScreen -> useChatEngine -> MessageBubble path; only
 * the WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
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

function history() {
  return [
    message(1, "user", "first question"),
    message(2, "assistant", "first answer"),
    message(3, "user", "write me a long report", false, {
      allowed: false,
      running: true,
      wrote_tools: [],
      turn_status: "running",
    } as never),
  ];
}

let MESSAGES = history();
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
  MESSAGES = history();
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

const RUNNING = {
  status: "running",
  wait_reason: null,
  turn_id: "srv-turn-1",
  user_message_id: "m-3",
};

const line = () =>
  screen.queryByText(/is working…|Thinking…|Using |Reading the results…|Asking |Choosing who/);

describe("ChatScreen — a running turn's progress line and dot", () => {
  it("the line follows the progress frames and gives way to the answer text; the dot is on the latest turn only", async () => {
    ACTIVE_TURN = RUNNING;
    const ws = await renderOpen("write me a long report");
    await waitFor(() => expect(screen.getByText("CollHive is working…")).toBeTruthy());
    // Detailed view off: the generic line, and ONE dot - the latest turn's.
    expect(screen.getAllByRole("img", { name: "Working" })).toHaveLength(1);
    expect(screen.queryAllByRole("img", { name: "Results ready" })).toHaveLength(0);

    await act(async () => {
      ws.triggerFrame({ type: "progress", turn_id: "srv-turn-1", kind: "thinking" });
    });
    expect(line()?.textContent).toBe("Thinking…");
    await act(async () => {
      ws.triggerFrame({
        type: "progress",
        turn_id: "srv-turn-1",
        kind: "using_tool",
        server_name: "Gmail",
      });
    });
    expect(line()?.textContent).toBe("Using Gmail…");
    // Not announced: the line has no live region.
    expect(line()?.closest("[aria-live]")).toBeNull();
    await act(async () => {
      ws.triggerFrame({ type: "progress", turn_id: "srv-turn-1", kind: "reading_results" });
    });
    expect(line()?.textContent).toBe("Reading the results…");

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: "srv-turn-1", content: "Chapter one" });
    });
    expect(screen.getByText("Chapter one")).toBeTruthy();
    expect(line()).toBeNull();
    // Still running: still Working.
    expect(screen.getAllByRole("img", { name: "Working" })).toHaveLength(1);

    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: "srv-turn-1",
        content: "Chapter one is done.",
        message_id: "m-4",
        user_message_id: "m-3",
      });
    });
    // The outcome, on the latest turn only; the earlier turn shows none.
    expect(screen.queryAllByRole("img", { name: "Working" })).toHaveLength(0);
    expect(screen.getAllByRole("img", { name: "Results ready" })).toHaveLength(1);
  });

  it("a reload mid-turn shows the current line from the turn_state frame", async () => {
    ACTIVE_TURN = RUNNING;
    const ws = await renderOpen("write me a long report");
    await act(async () => {
      ws.triggerFrame({
        type: "turn_state",
        conversation_id: CONV_ID,
        status: "running",
        turn_id: "srv-turn-1",
        text: "",
        progress: { kind: "consulting", persona_name: "Finance" },
      });
    });
    await waitFor(() => expect(line()?.textContent).toBe("Asking Finance…"));
  });

  it("an error ends the dot as Failed, on the latest turn only", async () => {
    ACTIVE_TURN = RUNNING;
    const ws = await renderOpen("write me a long report");
    await act(async () => {
      ws.triggerFrame({
        type: "error",
        turn_id: "srv-turn-1",
        code: "internal_error",
        detail: "boom",
        retryable: true,
        user_message_id: "m-3",
      });
    });
    expect(screen.getAllByRole("img", { name: "Failed" })).toHaveLength(1);
    expect(line()).toBeNull();
  });
});
