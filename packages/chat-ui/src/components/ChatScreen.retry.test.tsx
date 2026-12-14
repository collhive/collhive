/**
 * Which turn ChatScreen offers ↻ Retry on: the latest
 * turn only, when it may be retried. Drives the real ChatScreen ->
 * useChatSession -> useChatEngine -> MessageBubble path; only the
 * WebSocket and fetch seams are faked (the sociable strategy of the other
 * ChatScreen.* tests).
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
}

const CONV_ID = "conv-1";

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  isError = false,
  retry: { allowed: boolean; running?: boolean; wrote_tools: string[] | null } | null = null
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
function messages(wroteTools: string[] | null) {
  return [
    message(1, "user", "first question"),
    message(2, "assistant", "The AI model is temporarily unavailable.", true),
    message(3, "user", "second question", false, { allowed: true, wrote_tools: wroteTools }),
    message(4, "assistant", "The AI model is temporarily unavailable again.", true),
  ];
}
let MESSAGES = messages([]);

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
  MESSAGES = messages([]);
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
  await waitFor(() =>
    expect(screen.getByText("The AI model is temporarily unavailable again.")).toBeTruthy()
  );
}

describe("ChatScreen — ↻ Retry on the latest turn only", () => {
  it("offers Retry on the latest failed turn, not on an earlier one", async () => {
    await renderLoaded();
    expect(screen.getByText("The AI model is temporarily unavailable.")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
  });

  it("re-sends the latest prompt by id, under the same prompt, then hides Retry while pending", async () => {
    const user = userEvent.setup();
    await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Retry" }));

    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    const chat = ws.sent.filter((f) => "message" in f);
    expect(chat).toHaveLength(1);
    expect(chat[0]).toMatchObject({
      message: "second question",
      conversation_id: CONV_ID,
      retry_of: "m-3",
    });
    // The attempt is pending under the same prompt: still one user bubble
    // per prompt, and no Retry while it runs.
    expect(screen.getAllByText("second question")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("a reloaded turn that wrote asks first, with the server's tools; Cancel sends nothing", async () => {
    MESSAGES = messages(["create_order (Inventory)"]);
    const user = userEvent.setup();
    await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain(
      "This turn already ran create_order (Inventory) — retry anyway?"
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    expect(ws.sent.filter((f) => "message" in f)).toHaveLength(0);
  });

  it("a reloaded turn whose writes are unknown asks the generic question", async () => {
    MESSAGES = messages(null);
    const user = userEvent.setup();
    await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain(
      "This turn may already have run tools — retry anyway?"
    );
  });

  it("offers no Retry when the server does not allow it", async () => {
    MESSAGES = messages([]);
    MESSAGES[2] = { ...MESSAGES[2], retry: { allowed: false, wrote_tools: null } };
    await renderLoaded();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});
