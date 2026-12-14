/**
 * The other ways a conversation gets opened from the sidebar
 * side of ChatScreen also fold it on a narrow window: a history conversation
 * row, a Running automation with a delivery, the automation view's "open
 * thread", and "load a skill" (which instead leaves focus in the composer,
 * since the person asked to type). Real ChatScreen; only WebSocket + fetch
 * are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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

const PERSONA_ID = "persona-so";
const PERSONA = {
  id: PERSONA_ID,
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 1,
  automations: [
    {
      id: "instance-1",
      blueprint_id: "automation-1",
      display_name: "Daily Digest",
      next_run_at: "2026-08-25T09:00:00Z",
      enabled: true,
      status: "active",
    },
    {
      id: "instance-2",
      blueprint_id: "automation-2",
      display_name: "Month-End Close",
      next_run_at: "2026-08-26T09:00:00Z",
      enabled: true,
      status: "active",
    },
  ],
};
const SKILL = {
  id: "skill-1",
  name: "book-a-meeting",
  display_name: "Book a meeting",
  description: null,
  persona_ids: [PERSONA_ID],
  expects: null,
};
// Only automation-1 has delivered.
const DELIVERY = {
  id: "delivery-1",
  conversation_id: "conv-delivery",
  run_id: "run-1",
  automation_id: "automation-1",
  instance_id: "instance-1",
  persona_id: PERSONA_ID,
  display_name: "Daily Digest",
  run_at: "2026-08-24T09:00:00Z",
  message_count: 1,
  status: "success",
  token_usage: null,
};
const HISTORY_RUN = {
  id: "hrun-1",
  automation_id: "automation-1",
  display_name: "Daily Digest",
  status: "success",
  started_at: "2026-08-24T09:00:00Z",
  finished_at: "2026-08-24T09:01:00Z",
  conversation_id: "conv-history",
};
const INSTANCE_RUN = {
  id: "run-2",
  trigger: "manual",
  started_at: "2026-08-24T09:00:00Z",
  finished_at: "2026-08-24T09:01:00Z",
  status: "success",
  error: null,
  token_usage: null,
  conversation_id: "conv-thread",
};

// When set, one open conversation with this persona is listed.
let OPEN_PERSONAS: { id: string; name: string; icon_url: null; available: true }[] = [];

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
      return json({
        id: detail[1],
        created_at: "2026-08-24T09:00:00Z",
        last_message_at: "2026-08-24T09:00:00Z",
        message_count: 0,
        title: detail[1],
        pinned: false,
        personas: detail[1] === "conv-open" ? OPEN_PERSONAS : [],
        automation_id: null,
        messages: [],
        active_turn: null,
        is_monitoring: false,
      });
    }
    if (url.includes("/api/conversations/groups")) return json([]);
    if (url.includes("/api/conversations")) {
      return json(
        OPEN_PERSONAS.length > 0
          ? [
              {
                id: "conv-open",
                created_at: "2026-08-24T09:00:00Z",
                last_message_at: "2026-08-24T09:00:00Z",
                message_count: 0,
                title: "conv-open",
                pinned: false,
                automation_id: null,
                personas: OPEN_PERSONAS,
              },
            ]
          : []
      );
    }
    if (url.includes("/api/skills")) return json([SKILL]);
    if (url.includes("/api/automations/deliveries")) return json([DELIVERY]);
    if (url.includes("/api/automations/blueprints")) return json([]);
    if (url.includes("/api/automations/blocks")) return json([]);
    if (url.match(/\/api\/automations\/[^/]+\/runs/)) return json([INSTANCE_RUN]);
    if (url.match(/\/api\/automations\/(automation-1|automation-2)$/)) {
      const id = url.split("/api/automations/")[1];
      return json({
        id,
        instance_id: id === "automation-1" ? "instance-1" : "instance-2",
        blueprint_id: id,
        display_name: "Month-End Close",
        enabled: true,
        status: "active",
        created_at: "2026-07-01T00:00:00Z",
        updated_at: "2026-07-01T00:00:00Z",
        steps: [],
        edges: [],
        paths: [],
      });
    }
    if (url.includes(`/api/personas/${PERSONA_ID}/history`)) {
      return json({ conversations: [], runs: [HISTORY_RUN] });
    }
    if (url.includes("/api/personas")) return json([PERSONA]);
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
  OPEN_PERSONAS = [];
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  setWidth(originalWidth);
  vi.restoreAllMocks();
});

/** Boots at desktop width with the persona card open, then narrows. */
async function boot(width: number) {
  setWidth(1280);
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await screen.findAllByText("Sales Ops");
  // The only persona may already be open; open it when it is not.
  const expand = screen.queryByRole("button", { name: "Expand persona Sales Ops" });
  if (expand) await userEvent.click(expand);
  setWidth(width);
}

const rail = () => screen.queryByTitle("Expand sidebar");

describe("ChatScreen — other entry points fold the sidebar on a narrow window", () => {
  it("an automation's result-thread row folds it", async () => {
    await boot(390);
    await userEvent.click(
      await screen.findByRole("button", { name: /Open the thread of Daily Digest/ })
    );
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(document.activeElement).toBe(rail());
  });

  it("an automation's name (its page) folds it, whether or not it has a delivery", async () => {
    await boot(390);
    await userEvent.click(
      await screen.findByRole("button", { name: /^Open automation Daily Digest/ })
    );
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(document.activeElement).toBe(rail());
  });

  it("the automation view's 'open thread' folds it", async () => {
    await boot(390);
    // No delivery for this one: opens the automation view instead.
    await userEvent.click(
      await screen.findByRole("button", { name: /^Open automation Month-End Close/ })
    );
    await userEvent.click(await screen.findByText("open thread ›"));
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(document.activeElement).toBe(rail());
  });

  it("wide: none of them fold it", async () => {
    await boot(1280);
    await userEvent.click(
      await screen.findByRole("button", { name: /^Open automation Daily Digest/ })
    );
    await act(async () => {});
    expect(rail()).toBeNull();
  });

  it("loading a skill IN PLACE (the persona's conversation is open) folds it and leaves focus in the composer", async () => {
    OPEN_PERSONAS = [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }];
    await boot(390);
    fireEvent.click(
      await screen.findByRole("button", { name: "Use skill Book a meeting in this conversation" })
    );
    await waitFor(() => expect(rail()).not.toBeNull());
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Book a meeting");
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox")));
  });

  it("load a skill folds it and leaves focus in the composer", async () => {
    await boot(390);
    fireEvent.click(await screen.findByRole("button", { name: /skill Book a meeting$/ }));
    await waitFor(() => expect(rail()).not.toBeNull());
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByLabelText("Message composer").querySelector("textarea") ??
          screen.getByRole("textbox")
      )
    );
  });
});
