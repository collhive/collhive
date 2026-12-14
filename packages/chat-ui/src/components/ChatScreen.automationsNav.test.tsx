/**
 * Sociable tests for Automations as a nav destination in the main panel in
 * ChatScreen — replacing the old modal overlay
 * (`automationsOpen && <AutomationsPanel>` layered over the chat).
 *
 * Drives the real ChatScreen -> useChatSession -> SettingsMenu ->
 * AutomationsScreen path with only the WebSocket and fetch seams faked,
 * consistent with the sociable strategy used by the other ChatScreen.*
 * test files in this directory.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket — identical minimal fake to other ChatScreen tests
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
// Fake fetch — satisfies the HTTP init calls + the Automations endpoints
// AutomationsScreen calls on mount.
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
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations")) {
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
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

async function openSettingsMenuAndClickAutomations(user: ReturnType<typeof userEvent.setup>) {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
  await user.click(screen.getByRole("button", { name: /test/i }));
  await waitFor(() => expect(screen.getByRole("menuitem", { name: "Automations" })).toBeTruthy());
  await user.click(screen.getByRole("menuitem", { name: "Automations" }));
}

describe("ChatScreen — Automations as a nav destination in the main panel", () => {
  it("opens in the main panel: the sidebar stays and the conversation is hidden, not gone", async () => {
    const user = userEvent.setup();
    const adapter = makeAdapter();
    renderChatScreen(adapter);

    await openSettingsMenuAndClickAutomations(user);

    await waitFor(() => expect(screen.getByText("Automations")).toBeTruthy());
    expect(screen.getByText("Back to chat")).toBeTruthy();
    // The conversation (composer included) is kept mounted but hidden, and the
    // sidebar is still there.
    expect(screen.getByTestId("chat-panel").getAttribute("aria-hidden")).toBe("true");
    expect(screen.queryByPlaceholderText("Message…")).toBeNull();
    expect(screen.getByRole("complementary")).toBeTruthy();
  });

  it("returns to the chat screen when 'Back to chat' is clicked", async () => {
    const user = userEvent.setup();
    const adapter = makeAdapter();
    renderChatScreen(adapter);

    await openSettingsMenuAndClickAutomations(user);
    await waitFor(() => expect(screen.getByText("Back to chat")).toBeTruthy());

    await user.click(screen.getByText("Back to chat"));

    await waitFor(() => expect(screen.queryByText("Back to chat")).toBeNull());
    // Back on the chat screen — the composer's send button is present again.
    expect(screen.getByRole("button", { name: "Send" })).toBeTruthy();
  });
});
