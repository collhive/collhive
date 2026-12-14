/**
 * `usePersonas`/`useDeliveries` fetch exactly once, on
 * mount (packages/chat-core), and nothing previously ever called their
 * `refetch`. Two stale-state failure modes this closes:
 *
 *   1. Backing out of AutomationsScreen (pause/resume/delete an instance
 *      there) left the Workforce sidebar's Running row/"· N automations"
 *      count showing the pre-change state until a full reload.
 *   2. "Run now" refreshed the conversation list (so the run's monitoring
 *      thread appears under "Automations") but never the deliveries list,
 *      so the delivery thread strip had no data for the run that just
 *      completed (the sidebar's Deliveries section is gone).
 *
 * Drives the real ChatScreen -> AutomationsScreen path with only the
 * WebSocket and fetch seams faked — same sociable strategy as
 * ChatScreen.automationsNav.test.tsx, which this file borrows its harness
 * shape from.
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

const PERSONA_ID = "persona-1";
const INSTANCE_ID = "instance-1";
const AUTOMATION_ID = "automation-1";

function personaWithAutomations(automations: unknown[]) {
  return {
    id: PERSONA_ID,
    name: "Sales Ops",
    description: null,
    icon_url: null,
    skill_count: 0,
    automations,
  };
}

const RUNNING_AUTOMATION = {
  id: INSTANCE_ID,
  display_name: "Daily Digest",
  next_run_at: null,
  enabled: true,
  status: "active",
};

const AUTOMATION_OUT = {
  id: AUTOMATION_ID,
  instance_id: INSTANCE_ID,
  blueprint_id: AUTOMATION_ID,
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
  steps: [],
};

/**
 * Stateful fake fetch: `/api/personas` and `/api/automations/deliveries`
 * each return `beforeValue` the FIRST time and `afterValue` on every call
 * after that — modelling "the caller changed something in AutomationsScreen
 * and backed out" without needing a real backend. Every call is counted so
 * a test can assert a refetch actually happened, not just that the final
 * rendered state happens to look right.
 */
function makeFakeFetch(opts: {
  personasBefore: unknown[];
  personasAfter: unknown[];
  deliveriesBefore: unknown[];
  deliveriesAfter: unknown[];
  automations?: unknown[];
  /** Persona-history runs (the persona card's thread rows). */
  historyRuns?: unknown[];
  /** The delivery conversation opened from a thread row, by id. */
  conversationDetail?: { id: string } & Record<string, unknown>;
}) {
  const calls = { personas: 0, deliveries: 0, run: 0 };
  const tenantConfig = {
    detailed_view_mode: "default_off",
    app_display_name: "CollHive",
    welcome_message: null,
    support_email: null,
  };
  const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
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
    if (
      opts.conversationDetail &&
      url.includes(`/api/conversations/${opts.conversationDetail.id}`)
    ) {
      return Promise.resolve(
        new Response(JSON.stringify(opts.conversationDetail), { status: 200 })
      );
    }
    if (url.match(/\/api\/personas\/[^/]+\/history/)) {
      return Promise.resolve(
        new Response(JSON.stringify({ runs: opts.historyRuns ?? [] }), { status: 200 })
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
      calls.deliveries += 1;
      const body = calls.deliveries === 1 ? opts.deliveriesBefore : opts.deliveriesAfter;
      return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    }
    if (url.match(/\/api\/automations\/[^/]+\/run$/) && init?.method === "POST") {
      calls.run += 1;
      return Promise.resolve(
        new Response(JSON.stringify({ automation_id: AUTOMATION_ID, status: "started" }), {
          status: 202,
        })
      );
    }
    // onRunSettled now polls GET .../runs until a NEW terminal
    // run appears before refetching Deliveries — serve one immediately so
    // the poll (started right after the 202 above) resolves on its first
    // check rather than the test needing to wait out a real interval.
    if (url.match(/\/api\/automations\/[^/]+\/runs/)) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: "run-1",
              trigger: "manual",
              started_at: new Date().toISOString(),
              finished_at: new Date().toISOString(),
              status: "success",
              error: null,
              token_usage: null,
              conversation_id: null,
            },
          ]),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.endsWith("/api/automations")) {
      return Promise.resolve(new Response(JSON.stringify(opts.automations ?? []), { status: 200 }));
    }
    if (url.includes("/api/personas")) {
      calls.personas += 1;
      const body = calls.personas === 1 ? opts.personasBefore : opts.personasAfter;
      return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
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

async function openSettingsMenuAndClickAutomations(user: ReturnType<typeof userEvent.setup>) {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
  await user.click(screen.getByRole("button", { name: /test/i }));
  await waitFor(() => expect(screen.getByRole("menuitem", { name: "Automations" })).toBeTruthy());
  await user.click(screen.getByRole("menuitem", { name: "Automations" }));
  await waitFor(() => expect(screen.getByText("Back to chat")).toBeTruthy());
}

describe("ChatScreen — Workforce sidebar refetch on Automations round-trip", () => {
  it("closing Automations refetches personas — a deleted/disabled instance's Running row disappears", async () => {
    const user = userEvent.setup({ delay: null });
    const { fetchMock, calls } = makeFakeFetch({
      personasBefore: [personaWithAutomations([RUNNING_AUTOMATION])],
      personasAfter: [personaWithAutomations([])],
      deliveriesBefore: [],
      deliveriesAfter: [],
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    renderChatScreen(makeAdapter());

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    // The caller's only persona is pre-selected on a new conversation
    //so its card is already expanded — confirm the Running
    // row is there BEFORE.
    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(screen.getByTestId("workforce-automations")).toBeTruthy();

    await openSettingsMenuAndClickAutomations(user);
    await user.click(screen.getByText("Back to chat"));

    await waitFor(() => expect(calls.personas).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.getByText("No automations yet.")).toBeTruthy());
    expect(screen.queryByText("Daily Digest")).toBeNull();
  });

  it("Run now refetches the deliveries list (the thread strip's data), not just the conversation list", async () => {
    const user = userEvent.setup({ delay: null });
    const { fetchMock, calls } = makeFakeFetch({
      personasBefore: [],
      personasAfter: [
        personaWithAutomations([{ ...RUNNING_AUTOMATION, blueprint_id: AUTOMATION_ID }]),
      ],
      deliveriesBefore: [],
      deliveriesAfter: [
        {
          id: "delivery-1",
          conversation_id: "conv-1",
          run_id: "run-1",
          automation_id: AUTOMATION_ID,
          instance_id: INSTANCE_ID,
          persona_id: PERSONA_ID,
          display_name: "Daily Digest",
          run_at: "2026-08-24T09:00:00Z",
          message_count: 1,
          status: "success",
          token_usage: null,
        },
      ],
      automations: [AUTOMATION_OUT],
      historyRuns: [
        {
          id: "run-1",
          automation_id: AUTOMATION_ID,
          display_name: "Daily Digest",
          status: "success",
          started_at: "2026-08-24T09:00:00Z",
          finished_at: "2026-08-24T09:00:05Z",
          conversation_id: "conv-1",
        },
      ],
      conversationDetail: {
        id: "conv-1",
        created_at: "2026-08-24T09:00:00Z",
        last_message_at: "2026-08-24T09:00:00Z",
        message_count: 0,
        title: "Daily Digest",
        pinned: false,
        personas: [],
        automation_id: AUTOMATION_ID,
        automation_run_id: "run-1",
        branched_from_automation_id: null,
        branched_from_automation_name: null,
        messages: [],
      },
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;
    renderChatScreen(makeAdapter());

    await openSettingsMenuAndClickAutomations(user);

    const runButton = await screen.findByRole("button", { name: "Run automation now" });
    const deliveriesCallsBeforeRun = calls.deliveries;
    await user.click(runButton);

    await waitFor(() => expect(calls.run).toBe(1));
    await waitFor(() => expect(calls.deliveries).toBeGreaterThan(deliveriesCallsBeforeRun));

    // The call-count assertion above proves the run-settled refetch. This half
    // proves the data reaches the strip: back in chat, open the delivery's
    // thread from the persona card and the strip names the delivery. (The
    // "Back to chat" onClose refetch alone would also make the strip appear,
    // so it is not the proof of the settle refetch.)
    await user.click(screen.getByText("Back to chat"));
    const threadRow = await within(
      await screen.findByTestId("workforce-automations-list")
    ).findByTestId("automation-thread-row");
    await user.click(threadRow);
    const strip = await screen.findByTestId("delivery-thread-strip");
    expect(strip.textContent).toContain("Daily Digest");
  });
});
