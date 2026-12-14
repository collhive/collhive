/**
 * Sociable tests for the run-divider rendering in ChatScreen.
 *
 * Drives the real ChatScreen -> useChatSession -> useConversation -> hydrateTurns
 * path with only the WebSocket and fetch seams faked. Verifies that:
 *  - a conversation whose messages carry `automation_run_id` renders one
 *    "New run" divider per distinct run id, and
 *  - a normal conversation (no automation_run_id anywhere) renders none.
 *
 * Seams mocked: global WebSocket (transport), global fetch (HTTP).
 * Internal collaborators (ChatScreen, useChatSession, useConversation,
 * useChatEngine.hydrateTurns, RunDivider, MessageBubble) are all real.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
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

describe("ChatScreen — run divider", () => {
  it("renders one divider per distinct automation_run_id, none for plain turns", async () => {
    renderChatScreen([
      {
        sequence: 1,
        role: "user",
        content: "Summarise my unread emails",
        created_at: "2026-07-14T08:00:00Z",
        images: [],
        automation_run_id: "run-1",
      },
      {
        sequence: 2,
        role: "assistant",
        content: "You have 3 unread emails.",
        created_at: "2026-07-14T08:00:02Z",
        images: [],
        automation_run_id: "run-1",
      },
      {
        sequence: 3,
        role: "user",
        content: "Summarise my unread emails",
        created_at: "2026-07-15T08:00:00Z",
        images: [],
        automation_run_id: "run-2",
      },
      {
        sequence: 4,
        role: "assistant",
        content: "You have 0 unread emails.",
        created_at: "2026-07-15T08:00:02Z",
        images: [],
        automation_run_id: "run-2",
      },
    ]);

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => {
      expect(screen.getAllByTestId("run-divider")).toHaveLength(2);
    });
    expect(screen.getByText("You have 3 unread emails.")).toBeInTheDocument();
    expect(screen.getByText("You have 0 unread emails.")).toBeInTheDocument();
  });

  it("renders no divider for a conversation with no automation_run_id", async () => {
    renderChatScreen([
      {
        sequence: 1,
        role: "user",
        content: "Hello",
        created_at: "2026-07-14T08:00:00Z",
        images: [],
      },
      {
        sequence: 2,
        role: "assistant",
        content: "Hi there!",
        created_at: "2026-07-14T08:00:02Z",
        images: [],
      },
    ]);

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => {
      expect(screen.getByText("Hi there!")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("run-divider")).not.toBeInTheDocument();
  });
});
