/**
 * Sociable tests for the LocalFileButton integration in ChatScreen.
 *
 * Tests that:
 *  - The "Insert local file path" button is rendered when adapter.pickLocalFile is defined.
 *  - The button is ABSENT when adapter.pickLocalFile is undefined (web/mobile).
 *  - Clicking the button with a stubbed pickLocalFile inserts the returned path into
 *    the composer textarea.
 *  - Cancelling (null return) leaves the composer unchanged.
 *
 * Seams mocked: global WebSocket (transport), global fetch (HTTP init calls).
 * Internal collaborators (ChatScreen, useChatSession, useChatEngine, PlatformAdapter,
 * LocalFileButton) are all real — consistent with the sociable strategy.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket — identical minimal fake to other chat-core tests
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
// Fake fetch — satisfies the HTTP init calls from useChatEngine
// ---------------------------------------------------------------------------

function makeFakeFetch() {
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
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      // GET /api/conversations returns a plain ConversationSummary[] (not an
      // {items, total} envelope) — this mock previously had the wrong shape,
      // masked only because defaultTransport.fetch bound globalThis.fetch at
      // module-import time and never re-read it, so this mock was silently
      // never hit (requests leaked to the real network instead). See the
      // http.ts fix — now that the mock is actually reachable,
      // it needs to match the real response shape.
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Minimal adapter builder — a real object with required methods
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
// Render helper
// ---------------------------------------------------------------------------

function renderChatScreen(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  }
  const result = render(
    <Wrapper>
      <ChatScreen onSignOut={onSignOut} />
    </Wrapper>
  );
  return { ...result, onSignOut };
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  // The composer text is kept per conversation in localStorage.
  localStorage.clear();
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  // jsdom does not implement scrollIntoView — stub it to prevent unhandled errors
  // from useChatSession's auto-scroll effect.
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

describe("ChatScreen — LocalFileButton gating", () => {
  it("renders the 'Insert local file path' button when adapter.pickLocalFile is defined", async () => {
    const pickLocalFile = vi.fn().mockResolvedValue(null);
    const adapter = makeAdapter({ pickLocalFile });

    renderChatScreen(adapter);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Insert local file path" })).toBeInTheDocument();
    });
  });

  it("does NOT render the 'Insert local file path' button when adapter.pickLocalFile is absent", async () => {
    // Web/mobile adapter — no pickLocalFile
    const adapter = makeAdapter();

    renderChatScreen(adapter);

    // Wait for the component to settle (WS construction)
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    // The button must not be present
    expect(
      screen.queryByRole("button", { name: "Insert local file path" })
    ).not.toBeInTheDocument();
  });

  it("inserts the returned path into the composer textarea on click", async () => {
    const expectedPath = "/home/user/model.blend";
    const pickLocalFile = vi.fn().mockResolvedValue(expectedPath);
    const adapter = makeAdapter({ pickLocalFile });

    renderChatScreen(adapter);

    // Wait for the button to appear and for the WS to be constructed
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Insert local file path" })).toBeInTheDocument();
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

    // Open the WebSocket so canSend = true and the button is enabled
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    // Wait for the textarea to become enabled (canSend = true)
    await waitFor(() => {
      expect(screen.getByRole("textbox")).not.toBeDisabled();
    });

    await userEvent.click(screen.getByRole("button", { name: "Insert local file path" }));

    // The textarea should now contain the path
    await waitFor(() => {
      expect(screen.getByRole("textbox")).toHaveValue(expectedPath);
    });
  });

  it("does not modify the composer when the user cancels (null return)", async () => {
    const pickLocalFile = vi.fn().mockResolvedValue(null);
    const adapter = makeAdapter({ pickLocalFile });

    renderChatScreen(adapter);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Insert local file path" })).toBeInTheDocument();
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => {
      expect(screen.getByRole("textbox")).not.toBeDisabled();
    });

    await userEvent.click(screen.getByRole("button", { name: "Insert local file path" }));

    // pickLocalFile was called but returned null — textarea must stay empty
    await waitFor(() => {
      expect(pickLocalFile).toHaveBeenCalledOnce();
    });
    expect(screen.getByRole("textbox")).toHaveValue("");
  });

  it("appends the path with a leading space when the composer already has text", async () => {
    const expectedPath = "/tmp/render.png";
    const pickLocalFile = vi.fn().mockResolvedValue(expectedPath);
    const adapter = makeAdapter({ pickLocalFile });

    renderChatScreen(adapter);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Insert local file path" })).toBeInTheDocument();
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    // Wait for the textarea to become enabled
    await waitFor(() => {
      expect(screen.getByRole("textbox")).not.toBeDisabled();
    });

    // Type existing text first
    await userEvent.type(screen.getByRole("textbox"), "Open");

    // Now pick a file
    await userEvent.click(screen.getByRole("button", { name: "Insert local file path" }));

    await waitFor(() => {
      expect(screen.getByRole("textbox")).toHaveValue(`Open ${expectedPath}`);
    });
  });
});
