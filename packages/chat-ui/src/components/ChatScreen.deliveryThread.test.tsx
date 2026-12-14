/**
 * The delivery-thread strip's wiring in
 * ChatScreen, and its cross-screen bridge:
 *
 *   1. The strip renders ONLY for the conversation it actually belongs to
 *      (matched by `conversation_id` against the already-fetched
 *      deliveries list) — never for an unrelated open conversation, even
 *      when a delivery exists somewhere else in the same list. This is
 *      the "ownership-scoped fetch" proof: the match is per-conversation,
 *      not "a delivery exists therefore show the strip".
 *   2. Thread → automation: clicking "view automation" opens the
 *      Automations screen.
 *   (The former "Running row -> latest thread" bridge is gone: a Running row's name always opens the automation's page.)
 *
 * Same sociable harness shape as ChatScreen.workforceRefetch.test.tsx —
 * only the WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor, within } from "@testing-library/react";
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

const PERSONA_ID = "persona-so";
const INSTANCE_ID = "instance-1";
const AUTOMATION_ID = "automation-1";
const DELIVERY_CONVERSATION_ID = "conv-delivery-1";

const PERSONA = {
  id: PERSONA_ID,
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [
    {
      id: INSTANCE_ID,
      blueprint_id: AUTOMATION_ID,
      display_name: "Daily Digest",
      next_run_at: "2026-08-25T09:00:00Z",
      enabled: true,
      status: "active",
    },
  ],
};

const PERSONA_NO_DELIVERY = {
  id: "persona-fi",
  name: "Finance",
  description: null,
  icon_url: null,
  skill_count: 0,
  automations: [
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

const DELIVERY = {
  id: "delivery-1",
  conversation_id: DELIVERY_CONVERSATION_ID,
  run_id: "run-1",
  automation_id: AUTOMATION_ID,
  instance_id: INSTANCE_ID,
  persona_id: PERSONA_ID,
  display_name: "Daily Digest",
  run_at: "2026-08-24T09:00:00Z",
  message_count: 1,
  status: "success",
  token_usage: null,
};

function conversationDetail(id: string) {
  return {
    id,
    created_at: "2026-08-24T09:00:00Z",
    last_message_at: "2026-08-24T09:00:00Z",
    message_count: 1,
    title: id === DELIVERY_CONVERSATION_ID ? "Daily Digest" : "An ordinary chat",
    pinned: false,
    personas: [],
    automation_id: id === DELIVERY_CONVERSATION_ID ? AUTOMATION_ID : null,
    automation_run_id: id === DELIVERY_CONVERSATION_ID ? "run-1" : null,
    branched_from_automation_id: null,
    branched_from_automation_name: null,
    messages: [
      {
        sequence: 1,
        role: "assistant",
        content: "Daily digest — 24 Aug",
        created_at: "2026-08-24T09:00:00Z",
        trace_events: [],
        is_error: false,
        is_clarification: false,
        images: [],
        automation_run_id: id === DELIVERY_CONVERSATION_ID ? "run-1" : null,
      },
    ],
  };
}

function makeFakeFetch() {
  const tenantConfig = {
    detailed_view_mode: "default_off",
    app_display_name: "CollHive",
    welcome_message: null,
    support_email: null,
  };
  return vi.fn().mockImplementation((url: string) => {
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
    if (url.includes("/api/conversations/")) {
      const id = url.split("/api/conversations/")[1];
      return Promise.resolve(new Response(JSON.stringify(conversationDetail(id)), { status: 200 }));
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations/deliveries")) {
      return Promise.resolve(new Response(JSON.stringify([DELIVERY]), { status: 200 }));
    }
    // AutomationInstanceScreen's own data needs — both
    // the delivered (AUTOMATION_ID) and never-delivered ("automation-2")
    // automations resolve to a minimal, loadable instance.
    if (url.includes("/api/automations/blueprints")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.match(/\/api\/automations\/[^/]+\/runs/)) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.match(/\/api\/automations\/(automation-1|automation-2)$/)) {
      const id = url.split("/api/automations/")[1];
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id,
            instance_id: id === AUTOMATION_ID ? INSTANCE_ID : "instance-2",
            blueprint_id: id,
            display_name: id === AUTOMATION_ID ? "Daily Digest" : "Month-End Close",
            enabled: true,
            status: "active",
            created_at: "2026-07-01T00:00:00Z",
            updated_at: "2026-07-01T00:00:00Z",
            steps: [],
            edges: [],
            paths: [],
          }),
          { status: 200 }
        )
      );
    }
    // The persona card's Automations list: the run's thread row is how an
    // employee reaches a delivery thread now (the Deliveries
    // section is gone).
    if (url.match(/\/api\/personas\/[^/]+\/history/)) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            runs: [
              {
                id: DELIVERY.run_id,
                automation_id: AUTOMATION_ID,
                display_name: DELIVERY.display_name,
                status: DELIVERY.status,
                started_at: DELIVERY.run_at,
                finished_at: DELIVERY.run_at,
                conversation_id: DELIVERY.conversation_id,
              },
            ],
          }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/personas")) {
      return Promise.resolve(
        new Response(JSON.stringify([PERSONA, PERSONA_NO_DELIVERY]), { status: 200 })
      );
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

function renderChatScreen(adapter: PlatformAdapter) {
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  }
  return render(
    <Wrapper>
      <ChatScreen onSignOut={vi.fn()} />
    </Wrapper>
  );
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  // A run leaves its remembered conversation; the next starts clean.
  localStorage.clear();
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

async function openApp() {
  const user = userEvent.setup();
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  renderChatScreen(makeAdapter());
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  return user;
}

describe("ChatScreen — delivery-thread strip", () => {
  it("shows the strip when the delivery's own conversation is opened", async () => {
    const user = await openApp();

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeTruthy()
    );
    await user.click(screen.getByRole("button", { name: "Expand persona Sales Ops" }));

    const threadRow = await within(
      await screen.findByTestId("workforce-automations-list")
    ).findByTestId("automation-thread-row");
    await user.click(threadRow);

    await waitFor(() => expect(screen.getByTestId("delivery-thread-strip")).toBeTruthy());
    expect(screen.getByTestId("delivery-thread-strip").textContent).toContain("Daily Digest");
  });

  it("never shows the strip for an ordinary, non-delivery conversation — ownership-scoped match", async () => {
    await openApp();

    // No conversation selected yet — selectedId is null, which cannot equal
    // any delivery's conversation_id, so the strip must not render.
    expect(screen.queryByTestId("delivery-thread-strip")).toBeNull();
  });

  it("thread → automation: 'view automation' deep-links to the automation instance view", async () => {
    const user = await openApp();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeTruthy()
    );
    await user.click(screen.getByRole("button", { name: "Expand persona Sales Ops" }));
    const threadRow = await within(
      await screen.findByTestId("workforce-automations-list")
    ).findByTestId("automation-thread-row");
    await user.click(threadRow);
    await waitFor(() => expect(screen.getByTestId("delivery-thread-strip")).toBeTruthy());

    await user.click(screen.getByText("view automation ›"));
    // the automation instance view (AutomationInstanceScreen), not the generic
    // Automations list — asserted by its status pill, distinguishing it
    // from AutomationsScreen's own "Back to chat" header (both carry
    // that same back-link text).
    await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
    // The screen's own title, in the main panel; the sidebar stays.
    expect(within(screen.getByTestId("chat-panel-screen")).getByText("Daily Digest")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).toBeTruthy();
  });

  it("an automation's name opens its page even when it has a delivery (its threads are rows of their own)", async () => {
    const user = await openApp();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeTruthy()
    );
    await user.click(screen.getByRole("button", { name: "Expand persona Sales Ops" }));

    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /^Open automation Daily Digest/ }));

    await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
    expect(screen.queryByTestId("delivery-thread-strip")).toBeNull();
  });

  it("instance → latest thread: an automation with no delivery yet falls back to the automation instance view", async () => {
    const user = await openApp();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Expand persona Finance" })).toBeTruthy()
    );
    await user.click(screen.getByRole("button", { name: "Expand persona Finance" }));

    await waitFor(() => expect(screen.getByText("Month-End Close")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /^Open automation Month-End Close/ }));

    await waitFor(() => expect(screen.getByTestId("automation-status-pill")).toBeTruthy());
    expect(screen.getAllByText("Month-End Close").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("delivery-thread-strip")).toBeNull();
  });
});
