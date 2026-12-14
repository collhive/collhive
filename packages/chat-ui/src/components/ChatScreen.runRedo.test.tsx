/**
 * Continue / ↻ Retry under a failed automation run's failure
 * message in its delivery thread, through the real ChatScreen:
 * the server's `run_retry` on the message decides what shows, a click calls
 * the retry / continue route for that run, the run's Deliveries refetch once
 * the new run settles, a refusal shows under the message, and a run that
 * already wrote asks first.
 *
 * Same sociable harness as ChatScreen.deliveryThread.test.tsx — only the
 * WebSocket and fetch seams are faked.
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
        run_retry:
          id === DELIVERY_CONVERSATION_ID
            ? {
                automation_id: AUTOMATION_ID,
                run_id: "run-1",
                can_retry: true,
                can_continue: runOffer.canContinue,
                wrote: runOffer.wroteTools.length > 0,
                wrote_tools: runOffer.wroteTools,
              }
            : null,
      },
    ],
  };
}

const runOffer = { canContinue: true, wroteTools: [] as string[] };
let redoStatus = 202;
let redoBody: unknown = { automation_id: AUTOMATION_ID, status: "started" };
let deliveriesFetches = 0;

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
      deliveriesFetches += 1;
      return Promise.resolve(new Response(JSON.stringify([DELIVERY]), { status: 200 }));
    }
    if (/\/runs\/run-1\/(retry|continue)$/.test(url)) {
      return Promise.resolve(new Response(JSON.stringify(redoBody), { status: redoStatus }));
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
      // The new run, already settled (the poll after a Retry / Continue).
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: "run-2",
              started_at: "2099-01-01T00:00:00Z",
              status: "success",
              trigger: "manual",
            },
          ]),
          { status: 200 }
        )
      );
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
    // section was removed).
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
  runOffer.canContinue = true;
  runOffer.wroteTools = [];
  redoStatus = 202;
  redoBody = { automation_id: AUTOMATION_ID, status: "started" };
  deliveriesFetches = 0;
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
  const user = userEvent.setup({ delay: null });
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  renderChatScreen(makeAdapter());
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  return user;
}

async function openFailedRunThread() {
  const user = await openApp();
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeTruthy()
  );
  await user.click(screen.getByRole("button", { name: "Expand persona Sales Ops" }));
  const threadRow = await within(
    await screen.findByTestId("workforce-automations-list")
  ).findByTestId("automation-thread-row");
  await user.click(threadRow);
  await waitFor(() => expect(screen.getByTestId("run-redo-controls")).toBeTruthy());
  return user;
}

function calls(path: RegExp) {
  return (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(
    ([url, init]) => path.test(String(url)) && (init as RequestInit | undefined)?.method === "POST"
  );
}

describe("ChatScreen — failed run's Retry / Continue in its delivery thread", () => {
  it("Continue calls the continue route for that run, then Deliveries refetch", async () => {
    const user = await openFailedRunThread();
    const before = deliveriesFetches;
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(calls(/\/runs\/run-1\/continue$/)).toHaveLength(1));
    expect(calls(/\/runs\/run-1\/retry$/)).toHaveLength(0);
    await waitFor(() => expect(deliveriesFetches).toBeGreaterThan(before));
  });

  it("Retry runs at once when the run wrote nothing", async () => {
    const user = await openFailedRunThread();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls(/\/runs\/run-1\/retry$/)).toHaveLength(1));
  });

  it("a run that already wrote asks first, and Cancel starts nothing", async () => {
    runOffer.wroteTools = ["chat delivery"];
    const user = await openFailedRunThread();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain(
      "This run already ran chat delivery"
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(calls(/\/runs\/run-1\/retry$/)).toHaveLength(0);
  });

  it("after an edit only Retry shows", async () => {
    runOffer.canContinue = false;
    await openFailedRunThread();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("a refusal shows under the message", async () => {
    redoStatus = 409;
    redoBody = {
      detail: {
        code: "rerun_expired",
        message: "This run is more than 7 days old, so it can no longer be retried or continued.",
      },
    };
    const user = await openFailedRunThread();
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("7 days old"));
  });
});
