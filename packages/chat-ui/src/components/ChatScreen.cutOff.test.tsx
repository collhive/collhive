/**
 * An answer cut off by the model's output limit, through the real
 * ChatScreen -> useChatSession -> useChatEngine -> MessageBubble path: the
 * stored answer shows the note, Continue and Retry only on the latest turn,
 * Continue appends to the same bubble (one combined answer), and a reload shows
 * what the server stored. Only the WebSocket and fetch seams are faked.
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
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const CONV_ID = "conv-1";

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  isError = false,
  retry: { allowed: boolean; running?: boolean; wrote_tools: string[] | null } | null = null,
  cutOff = false
) {
  return {
    retry,
    cut_off: cutOff,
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
const PARTIAL = "The report covers revenue, costs and";
const NOTE = "This answer was cut off — the model reached its length limit.";

function messages(cutOff = true) {
  return [
    message(1, "user", "first question"),
    message(2, "assistant", "An earlier answer, cut off too.", false, null, true),
    message(3, "user", "second question", false, { allowed: true, wrote_tools: [] }),
    message(4, "assistant", PARTIAL, false, null, cutOff),
  ];
}
let MESSAGES = messages();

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
  MESSAGES = messages();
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

async function renderLoaded() {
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
  await waitFor(() => expect(screen.getByText(PARTIAL)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

describe("ChatScreen — a cut-off answer", () => {
  it("shows the note on both cut-off answers, the controls on the latest only", async () => {
    await renderLoaded();
    expect(screen.getAllByText(NOTE)).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Continue" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
    // The partial text is the answer, not an error.
    expect(screen.queryByText("No answer was received", { exact: false })).toBeNull();
  });

  it("Continue appends to the same bubble and ends as one combined answer", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Continue" }));
    const sent = ws.sent.filter((f) => "continue_of" in f);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ message: "", conversation_id: CONV_ID, continue_of: "m-4" });
    const turnId = sent[0].client_turn_id as string;
    // Pending: the controls go, the answer so far stays.
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByText(PARTIAL)).toBeTruthy();

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: turnId, content: " the outlook." });
    });
    await waitFor(() => expect(screen.getByText(`${PARTIAL} the outlook.`)).toBeTruthy());
    await act(async () => {
      ws.triggerFrame({
        type: "response",
        turn_id: turnId,
        content: `${PARTIAL} the outlook.`,
        cut_off: false,
        message_id: "m-4",
      });
    });
    // One combined bubble; its note is gone (the earlier answer keeps its own).
    await waitFor(() => expect(screen.getAllByText(NOTE)).toHaveLength(1));
    expect(screen.getAllByText(`${PARTIAL} the outlook.`)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
  });

  it("offers no Retry when the server does not allow it, but still Continue", async () => {
    MESSAGES[2] = { ...MESSAGES[2], retry: { allowed: false, wrote_tools: [] } };
    await renderLoaded();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Continue" })).toHaveLength(1);
  });

  it("a context-window cut-off words the note for the long conversation and offers Retry only", async () => {
    MESSAGES[3] = { ...MESSAGES[3], cut_off_reason: "context_window" } as never;
    await renderLoaded();
    expect(
      screen.getByText(/the conversation is too long for the model to finish it/)
    ).toBeTruthy();
    expect(screen.queryAllByRole("button", { name: "Continue" })).toHaveLength(0);
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
  });

  it("Retry re-sends the prompt by id and the partial stays above as the record", async () => {
    const user = userEvent.setup();
    const ws = await renderLoaded();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    const chat = ws.sent.filter((f) => "message" in f);
    expect(chat).toHaveLength(1);
    expect(chat[0]).toMatchObject({ message: "second question", retry_of: "m-3" });
    expect(chat[0]).not.toHaveProperty("continue_of");
    expect(screen.getByText(PARTIAL)).toBeTruthy();
    expect(screen.getAllByText("second question")).toHaveLength(1);
  });
});
