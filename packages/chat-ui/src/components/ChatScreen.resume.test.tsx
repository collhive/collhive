/**
 * Continue next to ↻ Retry on a failed turn whose tool calls the
 * server kept: shown on the latest turn only, when the server offers it (a
 * reload: `MessageOut.retry.can_continue`), sends `resume_of` with the stored
 * prompt's id and never asks "already ran … — retry anyway?". Drives the real
 * ChatScreen -> useChatSession -> useChatEngine -> MessageBubble path; only
 * the WebSocket and fetch seams are faked.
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
  retry: {
    allowed: boolean;
    running?: boolean;
    wrote_tools: string[] | null;
    can_continue?: boolean;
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

describe("ChatScreen — Continue a failed turn", () => {
  it("offers Continue before Retry on the latest failed turn only", async () => {
    await renderLoaded();
    expect(screen.getAllByRole("button", { name: "Continue" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
    const actions = screen.getByTestId("failed-turn-actions");
    const labels = Array.from(actions.querySelectorAll("button")).map((b) => b.textContent?.trim());
    expect(labels).toEqual(["Continue", "Retry"]);
  });

  it("draws its icon as decoration, not as text", async () => {
    await renderLoaded();
    const button = screen.getByRole("button", { name: "Continue" });
    expect(button.querySelector("svg")?.getAttribute("aria-hidden")).toBe("true");
    expect(button.textContent?.trim()).toBe("Continue");
  });

  it("offers Retry alone when the attempt kept no tool calls", async () => {
    MESSAGES = messages([], false);
    await renderLoaded();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
  });

  it("sends resume_of with the stored prompt, under the same prompt, then hides both while pending", async () => {
    const user = userEvent.setup();
    await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Continue" }));

    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    const chat = ws.sent.filter((f) => "message" in f);
    expect(chat).toHaveLength(1);
    expect(chat[0]).toMatchObject({ conversation_id: CONV_ID, resume_of: "m-3" });
    expect(chat[0].retry_of).toBeUndefined();
    expect(screen.getAllByText("second question")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("does not ask whether to run the earlier writes again - none runs again", async () => {
    MESSAGES = messages(["create_order (Inventory)"]);
    const user = userEvent.setup();
    await renderLoaded();

    await user.click(screen.getByRole("button", { name: "Continue" }));

    expect(screen.queryByTestId("retry-confirm")).toBeNull();
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    expect(ws.sent.filter((f) => "resume_of" in f)).toHaveLength(1);
  });

  it("offers neither when the server does not allow a retry", async () => {
    MESSAGES = messages([]);
    MESSAGES[2] = { ...MESSAGES[2], retry: { allowed: false, wrote_tools: null } };
    await renderLoaded();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});
