/**
 * The thread's summarised line through the real ChatScreen: a
 * conversation whose server flagged a prompt (`summary_note`) draws "Earlier
 * messages were summarised to keep this conversation going" there, and Show
 * summary reads the text from `GET /api/conversations/{id}/summary`.
 *
 * Seams mocked: global WebSocket (transport), global fetch (HTTP).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket — identical minimal fake to other chat-ui tests
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(_data: string) {}
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

// ---------------------------------------------------------------------------
// Fake fetch
// ---------------------------------------------------------------------------

const CONVERSATION_ID = "conv-1";

function makeFakeFetch(messages: unknown[]) {
  return vi.fn().mockImplementation((url: string) => {
    const tenantConfig = {
      detailed_view_mode: "default_off",
      app_display_name: "CollHive",
      welcome_message: null,
      support_email: null,
    };
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(new Response(JSON.stringify(tenantConfig), { status: 200 }));
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" }),
          { status: 200 }
        )
      );
    }
    if (url.includes(`/api/conversations/${CONVERSATION_ID}/summary`)) {
      return Promise.resolve(
        new Response(JSON.stringify({ text: "They are planning the launch.", updated_at: null }), {
          status: 200,
        })
      );
    }
    if (url.includes(`/api/conversations/${CONVERSATION_ID}`)) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: CONVERSATION_ID,
            created_at: "2026-07-14T08:00:00Z",
            last_message_at: "2026-07-14T08:00:05Z",
            message_count: messages.length,
            title: "Daily Digest",
            pinned: false,
            messages,
          }),
          { status: 200 }
        )
      );
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: CONVERSATION_ID,
              created_at: "2026-07-14T08:00:00Z",
              last_message_at: "2026-07-14T08:00:05Z",
              message_count: messages.length,
              title: "Daily Digest",
              pinned: false,
            },
          ]),
          { status: 200 }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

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

function renderChatScreen(messages: unknown[]) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(messages) as unknown as typeof fetch;
  const onSignOut = vi.fn();
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  }
  return render(
    <Wrapper>
      <ChatScreen onSignOut={onSignOut} />
    </Wrapper>
  );
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

function msg(sequence: number, role: "user" | "assistant", content: string, extra = {}) {
  return {
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-29T08:00:00Z",
    images: [],
    ...extra,
  };
}

async function open() {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
}

describe("ChatScreen - the summarised line", () => {
  it("draws the line once, at the flagged prompt, and Show summary reads the text", async () => {
    renderChatScreen([
      msg(1, "user", "first question"),
      msg(2, "assistant", "first answer"),
      msg(3, "user", "second question", { summary_note: true }),
      msg(4, "assistant", "second answer"),
      msg(5, "user", "third question"),
      msg(6, "assistant", "third answer"),
    ]);
    await open();
    await waitFor(() => expect(screen.getByText("third answer")).toBeInTheDocument());
    expect(screen.getAllByTestId("summary-note")).toHaveLength(1);
    expect(screen.getByTestId("summary-note")).toHaveTextContent(
      "Earlier messages were summarised to keep this conversation going"
    );
    await userEvent.click(screen.getByRole("button", { name: "Show summary" }));
    await waitFor(() =>
      expect(screen.getByTestId("summary-text")).toHaveTextContent("They are planning the launch.")
    );
  });

  it("draws nothing for a conversation that was never summarised", async () => {
    renderChatScreen([msg(1, "user", "hello"), msg(2, "assistant", "hi")]);
    await open();
    await waitFor(() => expect(screen.getByText("hi")).toBeInTheDocument());
    expect(screen.queryByTestId("summary-note")).not.toBeInTheDocument();
  });
});
