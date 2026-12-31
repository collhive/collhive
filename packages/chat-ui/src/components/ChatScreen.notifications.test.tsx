/**
 * Phone and desktop notifications in the chat screen: the settings menu's "Notifications" item
 * (only where the browser has a push device and the workspace allows it), the presence report
 * over the socket (which conversation is on screen, visible or not), and a tapped notification
 * opening its conversation.
 *
 * Sociable: the real ChatScreen -> useChatSession path, with only the WebSocket, fetch and the
 * browser's push device faked.
 */

import type { PlatformAdapter, PushDevice } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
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

  static instances = 0;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
    FakeWebSocket.instances += 1;
  }

  send(data: string) {
    this.sentFrames.push(JSON.parse(data));
  }
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const PERSONA = {
  id: "persona-1",
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 1,
  servers: [
    {
      mcp_server_id: "srv-crm",
      display_name: "CRM",
      tools: [{ name: "lookup", description: null, restricted: false }],
    },
  ],
};

// ---------------------------------------------------------------------------
// Fake fetch — satisfies the HTTP init calls + the Automations endpoints
// AutomationsScreen calls on mount.
// ---------------------------------------------------------------------------

/** The calls the chat made to this device's push routes, in order. */
let pushCalls: string[] = [];
/** What `GET /api/push/subscriptions/{hash}` answers: 404 = the server does not know the device. */
let pushSettingsStatus = 200;

function makeFakeFetch(me: Record<string, unknown>) {
  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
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
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", ...me }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/push/subscriptions/")) {
      pushCalls.push(`${method} push`);
      if (method === "GET") {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "not found" }), { status: pushSettingsStatus })
        );
      }
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (url.includes("/api/personas")) {
      return Promise.resolve(new Response(JSON.stringify([PERSONA]), { status: 200 }));
    }
    if (url.includes("/api/skills")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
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
  pushCalls = [];
  pushSettingsStatus = 200;
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  FakeWebSocket.instances = 0;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

const DEVICE = "d".repeat(64);

function makePush(subscribed = true): PushDevice {
  return {
    support: () => "supported",
    permission: () => "granted",
    requestPermission: async () => "granted",
    deviceId: async () => (subscribed ? DEVICE : null),
    subscribe: async () => ({
      endpoint: "https://p.example/x",
      p256dh: "p",
      auth: "a",
      label: null,
    }),
    unsubscribe: async () => {},
  };
}

async function renderWith(me: Record<string, unknown>, adapter: PlatformAdapter) {
  globalThis.fetch = makeFakeFetch(me) as unknown as typeof fetch;
  renderChatScreen(adapter);
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
}

const presenceFrames = () =>
  (FakeWebSocket.lastInstance?.sentFrames ?? []).filter((f) => f.type === "presence");

describe("ChatScreen - the Notifications item", () => {
  it("is in the settings menu when the browser can push and the workspace allows it", async () => {
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push: makePush() }));
    await userEvent.click(screen.getByRole("button", { name: /test/i }));
    expect(await screen.findByRole("menuitem", { name: "Notifications" })).toBeTruthy();
  });

  it("is hidden when the workspace turned notifications off", async () => {
    await renderWith({ push_notifications_enabled: false }, makeAdapter({ push: makePush() }));
    await userEvent.click(screen.getByRole("button", { name: /test/i }));
    await screen.findByRole("menuitem", { name: "Automations" });
    expect(screen.queryByRole("menuitem", { name: "Notifications" })).toBeNull();
  });

  it("is hidden on a platform without a push device", async () => {
    await renderWith({ push_notifications_enabled: true }, makeAdapter());
    await userEvent.click(screen.getByRole("button", { name: /test/i }));
    await screen.findByRole("menuitem", { name: "Automations" });
    expect(screen.queryByRole("menuitem", { name: "Notifications" })).toBeNull();
  });

  it("opens the panel", async () => {
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push: makePush() }));
    await userEvent.click(screen.getByRole("button", { name: /test/i }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Notifications" }));
    expect(await screen.findByTestId("notifications-panel")).toBeTruthy();
  });
});

describe("ChatScreen - presence", () => {
  it("reports the window as visible, on no conversation yet, once the socket is open", async () => {
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push: makePush() }));
    await waitFor(() => expect(presenceFrames().length).toBeGreaterThan(0));
    expect(presenceFrames()[0]).toEqual({
      type: "presence",
      conversation_id: null,
      visible: true,
    });
  });

  it("reports on a device with no push subscription, and on a platform with no push device", async () => {
    // A window with notifications off still silences the other devices' notifications.
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push: makePush(false) }));
    await waitFor(() => expect(presenceFrames().length).toBeGreaterThan(0));
    cleanup();
    await renderWith({ push_notifications_enabled: true }, makeAdapter());
    await waitFor(() => expect(presenceFrames().length).toBeGreaterThan(0));
  });

  it("reports nothing when the workspace turned notifications off", async () => {
    await renderWith({ push_notifications_enabled: false }, makeAdapter({ push: makePush() }));
    await new Promise((r) => setTimeout(r, 50));
    expect(presenceFrames()).toEqual([]);
  });

  it("reports hidden when the page goes to the background", async () => {
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push: makePush() }));
    await waitFor(() => expect(presenceFrames().length).toBeGreaterThan(0));
    Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    try {
      await waitFor(() => expect(presenceFrames().at(-1)?.visible).toBe(false));
    } finally {
      Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
    }
  });
});

describe("ChatScreen - this device's subscription and the session", () => {
  it("Sign out removes this device's subscription while the session still exists, then signs out", async () => {
    const events: string[] = [];
    const push = { ...makePush(), unsubscribe: vi.fn(async () => void events.push("unsubscribe")) };
    globalThis.fetch = makeFakeFetch({
      push_notifications_enabled: true,
    }) as unknown as typeof fetch;
    const base = globalThis.fetch;
    globalThis.fetch = vi.fn((url: string, init?: RequestInit) => {
      if (String(url).includes("/api/push/subscriptions/") && init?.method === "DELETE") {
        events.push("delete");
      }
      return (base as unknown as typeof fetch)(url, init);
    }) as unknown as typeof fetch;
    const onSignOut = vi.fn(() => void events.push("signOut"));
    render(
      <PlatformAdapterProvider adapter={makeAdapter({ push })}>
        <ChatScreen onSignOut={onSignOut} />
      </PlatformAdapterProvider>
    );
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });
    await userEvent.click(await screen.findByRole("button", { name: /test/i }));
    await userEvent.click(await screen.findByText("Sign out"));
    await waitFor(() => expect(onSignOut).toHaveBeenCalledOnce());
    expect(events).toEqual(["delete", "unsubscribe", "signOut"]);
  });

  it("drops a subscription the server does not know for this employee when the chat loads", async () => {
    pushSettingsStatus = 404;
    const push = { ...makePush(), unsubscribe: vi.fn(async () => {}) };
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push }));
    await waitFor(() => expect(push.unsubscribe).toHaveBeenCalledOnce());
    expect(pushCalls).toContain("GET push");
  });

  it("keeps it when the server knows the device", async () => {
    const push = { ...makePush(), unsubscribe: vi.fn(async () => {}) };
    await renderWith({ push_notifications_enabled: true }, makeAdapter({ push }));
    await waitFor(() => expect(pushCalls).toContain("GET push"));
    expect(push.unsubscribe).not.toHaveBeenCalled();
  });
});
