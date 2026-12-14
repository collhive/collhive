/**
 * Proves the
 * History-refetch site `ChatScreen`'s `onConversationCreated` bumps
 * (`historyRefreshToken`), and that the bump actually reaches a SECOND
 * `GET /api/personas/{id}/history` request while the persona's card is
 * expanded. (The two `onRunSettled` sites bump it too:
 * AutomationsScreen/AutomationInstanceScreen open in the main panel and the
 * sidebar, with its History section, stays live while they are open; they
 * had been removed when those screens replaced the sidebar.)
 *
 * Drives the real ChatScreen -> useChatSession -> useChatEngine stack;
 * only the global WebSocket and fetch are faked — same sociable strategy
 * as `ChatScreen.workforceRefetch.test.tsx`, which this file borrows its
 * fetch-dispatcher shape from.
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

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(_data: string) {}
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

const PERSONA_ID = "persona-1";

function makeFakeFetch() {
  const calls = { history: 0 };
  const tenantConfig = {
    detailed_view_mode: "default_off",
    app_display_name: "CollHive",
    welcome_message: null,
    support_email: null,
  };
  const fetchMock = vi.fn().mockImplementation((url: string) => {
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(new Response(JSON.stringify(tenantConfig), { status: 200 }));
    }
    if (url.includes("/api/skills")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" }),
          { status: 200 }
        )
      );
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations/deliveries")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes(`/api/personas/${PERSONA_ID}/history`)) {
      calls.history += 1;
      return Promise.resolve(
        new Response(JSON.stringify({ conversations: [], runs: [] }), { status: 200 })
      );
    }
    if (url.includes("/api/personas")) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: PERSONA_ID,
              name: "Sales Ops",
              description: null,
              icon_url: null,
              skill_count: 0,
              automations: [],
            },
          ]),
          { status: 200 }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
  return { fetchMock, calls };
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

function renderChatScreen(adapter: PlatformAdapter) {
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

describe("ChatScreen — persona History refetch on conversation_created", () => {
  it("a conversation_created frame refetches the expanded persona's history — a SECOND GET /api/personas/{id}/history", async () => {
    const { fetchMock, calls } = makeFakeFetch();
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    renderChatScreen(makeAdapter());

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    await act(async () => {
      ws.triggerOpen();
    });

    // The caller's only persona is pre-selected on a new
    // conversation, so its card is already the default-expanded one — no
    // click needed. The FIRST fetch — lazy, on the card expanding.
    await waitFor(() => expect(calls.history).toBe(1));
    await waitFor(() => expect(screen.getByText("Recent conversations")).toBeTruthy());

    // The server creates a new conversation under the (pre-selected) persona
    // — so the card stays expanded, and the refetch is what's under test.
    await act(async () => {
      ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-new",
        personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
      });
    });

    await waitFor(() => expect(calls.history).toBe(2));
  });
});
