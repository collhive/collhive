/**
 * On a narrow window, choosing a conversation or "+ New" in the
 * sidebar folds it to the 28px rail (session-local: the stored
 * `sidebarCollapsed` setting is not written), keyboard focus moves to the
 * rail's `›`, and `›` reopens it. At desktop width nothing changes. Width is
 * read at the moment of choosing. Drives the real ChatScreen; only the
 * WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { getSetting, PlatformAdapterProvider } from "@collhive/chat-core";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeConversation, makeGroup } from "../testing/conversationGroups";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  constructor(readonly url: string) {
    FakeWebSocket.lastInstance = this;
  }
  send(_data: string) {}
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

const LIST = [
  makeConversation({ id: "open", title: "Opens first" }),
  makeConversation({ id: "a", title: "Second chat" }),
];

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
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && detail[1] !== "groups") {
      const row = LIST.find((c) => c.id === detail[1]);
      return json({ ...row, is_monitoring: false, messages: [], active_turn: null });
    }
    if (url.includes("/api/conversations/groups")) {
      return json([makeGroup({ conversations: LIST })]);
    }
    if (url.includes("/api/conversations")) return json(LIST);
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
const originalWidth = window.innerWidth;

function setWidth(w: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: w });
}

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  window.localStorage.clear();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  setWidth(originalWidth);
  vi.restoreAllMocks();
});

/** Boot at `bootWidth`, wait for the list, then switch to `width` (the
 * width is read at the moment of choosing, not at load). */
async function boot(width: number, bootWidth = 1280) {
  setWidth(bootWidth);
  FakeWebSocket.lastInstance = null;
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.queryByText("Second chat") ?? rail()).toBeTruthy());
  setWidth(width);
}

const rail = () => screen.queryByTitle("Expand sidebar");

describe("ChatScreen — narrow window folds the sidebar on choosing", () => {
  it("narrow + select: folds to the rail, focus on the rail button, setting untouched, thread stays", async () => {
    await boot(390);
    await userEvent.click(screen.getByText("Second chat"));
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(screen.queryByText("Second chat")).toBeNull();
    expect(document.activeElement).toBe(rail());
    expect(getSetting("sidebarCollapsed")).toBeUndefined();
    expect(screen.getByLabelText("Message composer")).toBeTruthy();
  });

  it("narrow + New: folds to the rail", async () => {
    await boot(390);
    await userEvent.click(screen.getByRole("button", { name: /New/ }));
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(document.activeElement).toBe(rail());
    expect(getSetting("sidebarCollapsed")).toBeUndefined();
  });

  it("wide + select: the sidebar stays open", async () => {
    await boot(1280);
    await userEvent.click(screen.getByText("Second chat"));
    await act(async () => {});
    expect(rail()).toBeNull();
    expect(screen.getByText("Second chat")).toBeTruthy();
  });

  it("› reopens the folded sidebar", async () => {
    await boot(390);
    await userEvent.click(screen.getByText("Second chat"));
    await waitFor(() => expect(rail()).not.toBeNull());
    await userEvent.click(rail() as HTMLElement);
    await waitFor(() => expect(screen.getByText("Second chat")).toBeTruthy());
    expect(rail()).toBeNull();
  });

  it("narrow: tapping › or ‹ stores nothing, and a remount at phone width starts collapsed", async () => {
    await boot(390, 390);
    await waitFor(() => expect(rail()).not.toBeNull());
    await userEvent.click(rail() as HTMLElement);
    await waitFor(() => expect(screen.getByTitle("Collapse sidebar")).toBeTruthy());
    expect(getSetting("sidebarCollapsed")).toBeUndefined();

    await userEvent.click(screen.getByTitle("Collapse sidebar"));
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(getSetting("sidebarCollapsed")).toBeUndefined();

    // Open it again, then remount: the open state was session-only.
    await userEvent.click(rail() as HTMLElement);
    await waitFor(() => expect(screen.getByTitle("Collapse sidebar")).toBeTruthy());
    cleanup();
    await boot(390, 390);
    await waitFor(() => expect(rail()).not.toBeNull());
  });

  it("wide: the toggle still stores the choice", async () => {
    await boot(1280);
    await userEvent.click(screen.getByTitle("Collapse sidebar"));
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(getSetting("sidebarCollapsed")).toBe(true);
    await userEvent.click(rail() as HTMLElement);
    await waitFor(() => expect(screen.getByTitle("Collapse sidebar")).toBeTruthy());
    expect(getSetting("sidebarCollapsed")).toBe(false);
  });
});
