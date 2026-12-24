/**
 * The Dashboard in the shared chat screen: its sidebar entry with the live
 * "Needs you" badge, the screen it opens in the main panel (five sections, five
 * rows and "Show all"), and the quick actions - Stop and Approve / Decline go
 * over the chat socket as the same frames the conversation sends. Drives the real
 * ChatScreen -> useChatEngine -> sidebar path; only the WebSocket and fetch seams
 * are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import type { ConversationSummary, DashboardOut } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeConversation } from "../testing/conversationGroups";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly sent: Record<string, unknown>[] = [];
  constructor(readonly url: string) {
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
  ofType(type: string) {
    return this.sent.filter((f) => f.type === type);
  }
}

let LIST: ConversationSummary[] = [];
let DASH: DashboardOut = { conversations: [], truncated: false, running_runs: [], recent_runs: [] };
let AUTOMATIONS: Record<string, unknown>[] = [];
let dashboardReads = 0;

function row(c: ConversationSummary, pause: unknown = null) {
  return { conversation: c, pause };
}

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
    if (url.includes("/api/dashboard")) {
      dashboardReads += 1;
      return json(DASH);
    }
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && !["groups"].includes(detail[1])) {
      const found = LIST.find((c) => c.id === detail[1]);
      return json({ ...found, is_monitoring: false, messages: [], active_turn: null });
    }
    if (url.includes("/api/conversations/groups")) return json([]);
    if (url.includes("/api/conversations")) return json(LIST);
    if (url.endsWith("/api/personas")) {
      return json([
        {
          id: "p1",
          name: "Sales Ops",
          description: null,
          icon_url: null,
          skill_count: 0,
          automations: AUTOMATIONS,
        },
      ]);
    }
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

beforeEach(() => {
  localStorage.clear();
  LIST = [];
  DASH = { conversations: [], running_runs: [], recent_runs: [] };
  AUTOMATIONS = [];
  dashboardReads = 0;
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

async function boot() {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByTestId("sidebar-dashboard")).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

async function openDashboard() {
  fireEvent.click(screen.getByTestId("sidebar-dashboard"));
  await waitFor(() => expect(screen.getByTestId("dashboard-screen")).toBeTruthy());
}

const conv = (id: string, over: Partial<ConversationSummary> = {}) =>
  makeConversation({
    id,
    title: `Chat ${id}`,
    personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
    ...over,
  });

describe("ChatScreen — the Dashboard", () => {
  it("is not the landing screen: it opens only from its sidebar entry", async () => {
    await boot();
    expect(screen.queryByTestId("dashboard-screen")).toBeNull();
    await openDashboard();
    for (const id of ["needs-you", "running", "ready", "coming-up", "recently"]) {
      expect(screen.getByTestId(`dashboard-section-${id}`)).toBeTruthy();
    }
    // Empty sections say so in a line.
    expect(screen.getByText("Nothing needs you")).toBeTruthy();
    expect(screen.queryByTestId("sidebar-dashboard-badge")).toBeNull();
  });

  it("the badge counts the Needs-you items and follows the user channel", async () => {
    const failed = conv("f", { activity: "failed" });
    DASH = { conversations: [row(failed)], running_runs: [], recent_runs: [] };
    AUTOMATIONS = [
      {
        id: "i1",
        blueprint_id: "a1",
        display_name: "Weekly digest",
        enabled: true,
        status: "error",
        needs_tool_approval: false,
        next_run_at: null,
      },
    ];
    const ws = await boot();
    await waitFor(() =>
      expect(screen.getByTestId("sidebar-dashboard-badge").textContent).toBe("2")
    );
    // The failed conversation was dealt with elsewhere: its dot clears, the count follows.
    const readsBefore = dashboardReads;
    DASH = { conversations: [row(conv("f"))], running_runs: [], recent_runs: [] };
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "f", activity: null });
    });
    await waitFor(
      () => expect(screen.getByTestId("sidebar-dashboard-badge").textContent).toBe("1"),
      {
        timeout: 3000,
      }
    );
    // One read for the frame (no polling behind it).
    expect(dashboardReads).toBe(readsBefore + 1);
  });

  it("shows five rows, the total in the heading, and 'Show all' for the rest", async () => {
    DASH = {
      conversations: Array.from({ length: 7 }, (_, i) =>
        row(
          conv(`r${i}`, {
            activity: "ready",
            last_message_at: `2026-12-24T0${i}:00:00Z`,
          })
        )
      ),
      running_runs: [],
      recent_runs: [],
    };
    await boot();
    await openDashboard();
    const section = screen.getByTestId("dashboard-section-ready");
    await waitFor(() => expect(within(section).getAllByTestId("dashboard-item")).toHaveLength(5));
    expect(screen.getByTestId("dashboard-count-ready").textContent).toBe("7");
    // Newest first.
    expect(within(section).getAllByTestId("dashboard-item")[0].textContent).toContain("Chat r6");
    fireEvent.click(screen.getByTestId("dashboard-show-all-ready"));
    expect(within(section).getAllByTestId("dashboard-item")).toHaveLength(7);
  });

  it("prints the counts of a cut list as lower bounds, with the badge", async () => {
    DASH = {
      conversations: Array.from({ length: 6 }, (_, i) =>
        row(conv(`f${i}`, { activity: "failed" }))
      ),
      truncated: true,
      running_runs: [],
      recent_runs: [],
    };
    await boot();
    await openDashboard();
    await waitFor(() =>
      expect(screen.getByTestId("dashboard-count-needs-you").textContent).toBe("6+")
    );
    expect(screen.getByTestId("dashboard-show-all-needs-you").textContent).toContain("6+");
    expect(screen.getByTestId("sidebar-dashboard-badge").textContent).toBe("6+");
    // Coming up is not fed by the cut list.
    expect(screen.getByTestId("dashboard-count-coming-up").textContent).toBe("0");
  });

  it("does not claim an empty section is empty when the list was cut", async () => {
    DASH = {
      conversations: [row(conv("r1", { activity: "ready" }))],
      truncated: true,
      running_runs: [],
      recent_runs: [],
    };
    await boot();
    await openDashboard();
    const running = await screen.findByTestId("dashboard-section-running");
    expect(running.textContent).toContain("None among your most recent conversations");
    expect(running.textContent).not.toContain("Nothing is running");
  });

  it("Stop on a running chat turn sends the conversation's own stop frame", async () => {
    DASH = {
      conversations: [row(conv("b1", { activity: "busy" }))],
      running_runs: [],
      recent_runs: [],
    };
    const ws = await boot();
    await openDashboard();
    const section = screen.getByTestId("dashboard-section-running");
    await waitFor(() => expect(within(section).getByTestId("dashboard-stop")).toBeTruthy());
    fireEvent.click(within(section).getByRole("button", { name: "Stop Chat b1" }));
    expect(ws.ofType("stop")).toEqual([{ type: "stop", conversation_id: "b1" }]);
  });

  it("Approve answers the paused tool card with the conversation's own reply frame", async () => {
    DASH = {
      conversations: [
        row(conv("c1", { activity: "needs_input" }), {
          reason: "tool_confirm",
          turn_id: "t1",
          confirm: {
            request_id: "req-1",
            tool: "Send email",
            server: "Mail",
            arguments: [{ name: "to", value: "ana@example.com", truncated: false }],
            more_arguments: 0,
            dont_ask_again_offered: false,
            destructive: false,
          },
        }),
      ],
      running_runs: [],
      recent_runs: [],
    };
    const ws = await boot();
    await openDashboard();
    const card = await screen.findByTestId("tool-confirm-prompt");
    expect(card.textContent).toContain("Send email");
    expect(card.textContent).toContain("ana@example.com");
    fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
    expect(ws.ofType("tool_confirm_reply")).toEqual([
      { type: "tool_confirm_reply", request_id: "req-1", conversation_id: "c1", approved: true },
    ]);
    // The server subscribes the socket to the resumed turn; a conversation that is not the open one is let go again.
    expect(ws.ofType("unwatch")).toEqual([{ type: "unwatch", conversation_id: "c1" }]);
  });

  it("Decline sends approved: false", async () => {
    DASH = {
      conversations: [
        row(conv("c1", { activity: "needs_input" }), {
          reason: "tool_confirm",
          confirm: {
            request_id: "req-2",
            tool: "Delete file",
            server: "Files",
            arguments: [],
            more_arguments: 0,
            dont_ask_again_offered: false,
            destructive: true,
          },
        }),
      ],
      running_runs: [],
      recent_runs: [],
    };
    const ws = await boot();
    await openDashboard();
    const card = await screen.findByTestId("tool-confirm-prompt");
    fireEvent.click(within(card).getByRole("button", { name: "Decline" }));
    expect(ws.ofType("tool_confirm_reply")[0]).toMatchObject({
      request_id: "req-2",
      approved: false,
    });
  });

  it("a persona's question has no quick action: its row opens the conversation", async () => {
    LIST = [conv("c1")];
    DASH = {
      conversations: [row(conv("c1", { activity: "needs_input" }), { reason: "user_choice" })],
      running_runs: [],
      recent_runs: [],
    };
    await boot();
    await openDashboard();
    const section = screen.getByTestId("dashboard-section-needs-you");
    await waitFor(() => expect(within(section).getAllByTestId("dashboard-item")).toHaveLength(1));
    expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
    expect(within(section).queryByTestId("dashboard-stop")).toBeNull();
    fireEvent.click(within(section).getByText("Chat c1"));
    await waitFor(() => expect(screen.queryByTestId("dashboard-screen")).toBeNull());
  });

  it("an automation row opens its page", async () => {
    AUTOMATIONS = [
      {
        id: "i1",
        blueprint_id: "a1",
        display_name: "Weekly digest",
        enabled: true,
        status: "active",
        needs_tool_approval: true,
        next_run_at: null,
      },
    ];
    await boot();
    await waitFor(() =>
      expect(screen.getByTestId("sidebar-dashboard-badge").textContent).toBe("1")
    );
    await openDashboard();
    const section = screen.getByTestId("dashboard-section-needs-you");
    expect(within(section).getByText("Needs tool approval")).toBeTruthy();
    fireEvent.click(within(section).getByText("Weekly digest"));
    await waitFor(() => expect(screen.queryByTestId("dashboard-screen")).toBeNull());
  });

  it("an automation run starting is one frame and one read; a rename patches the title with none", async () => {
    DASH = {
      conversations: [row(conv("c1", { activity: "ready" }))],
      running_runs: [],
      recent_runs: [],
    };
    const ws = await boot();
    await openDashboard();
    await waitFor(() => expect(screen.getAllByText("Chat c1").length).toBeGreaterThan(0));
    const before = dashboardReads;
    DASH = {
      ...DASH,
      running_runs: [
        {
          run_id: "r1",
          automation_id: "a1",
          display_name: "Nightly sync",
          persona_id: "p1",
          status: "running",
          trigger: "scheduled",
          started_at: "2026-12-24T09:00:00Z",
        },
      ],
    };
    await act(async () => {
      ws.triggerFrame({
        type: "automation_run_state",
        instance_id: "i1",
        run_id: "r1",
        status: "running",
      });
    });
    await waitFor(() => expect(screen.getByText("Nightly sync")).toBeTruthy(), { timeout: 3000 });
    expect(dashboardReads).toBe(before + 1);

    await act(async () => {
      ws.triggerFrame({ type: "conversation_renamed", conversation_id: "c1", title: "Renamed" });
    });
    expect(screen.getAllByText("Renamed").length).toBeGreaterThan(0);
    await new Promise((r) => setTimeout(r, 600));
    expect(dashboardReads).toBe(before + 1);
  });

  it("a frame that moves nothing the dashboard shows does not read it", async () => {
    const ws = await boot();
    const before = dashboardReads;
    await act(async () => {
      ws.triggerFrame({ type: "turn_alive" });
    });
    await new Promise((r) => setTimeout(r, 600));
    expect(dashboardReads).toBe(before);
  });
});
