/**
 * Sociable, ChatScreen-level tests for creating an employee's own
 * automation ON a persona: "+ New automation" on
 * persona A's Workforce card carries A through the creation screen into the
 * Automations screen's create flow, which skips the persona step and creates
 * the automation with `persona_id = A`; and a Running row for an OWN
 * automation opens its detail with the persona shown read-only.
 *
 * Drives the real ChatScreen stack; only the global WebSocket and fetch are
 * faked (same harness shape as ChatScreen.loadSkill.test.tsx).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

const SALES = { id: "persona-sales", name: "Sales Ops" };
const SUPPORT = { id: "persona-support", name: "Support" };

const OWN_AUTOMATION = {
  id: "auto-own",
  instance_id: "inst-own",
  blueprint_id: "auto-own",
  display_name: "Weekly pipeline",
  enabled: true,
  status: "active",
  persona_id: SALES.id,
  persona_name: SALES.name,
  persona_reachable: true,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  steps: [],
  edges: [],
  paths: [],
};

const SCHEDULED = {
  id: "trigger-1",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  description: null,
  parameter_schema: {},
};
const CHAT = {
  id: "delivery-1",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat",
  description: null,
  parameter_schema: {},
};
const AI_STEP = {
  id: "action-1",
  kind: "action",
  subtype: "ai_step",
  display_name: "AI step",
  description: null,
  parameter_schema: {},
};

interface Captured {
  createBody: Record<string, unknown> | null;
  blockQueries: string[];
}

function makeFakeFetch(captured: Captured, opts: { ownRunning?: boolean } = {}) {
  const json = (body: unknown, status = 200) =>
    Promise.resolve(new Response(JSON.stringify(body), { status }));
  return vi.fn().mockImplementation((input: string | Request | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.includes("/api/tenant/config")) {
      return json({
        detailed_view_mode: "default_off",
        app_display_name: "CollHive",
        welcome_message: null,
        support_email: null,
      });
    }
    if (url.includes("/api/skills")) return json([]);
    if (url.includes("/api/me")) {
      return json({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" });
    }
    if (url.includes("/api/personas")) {
      return json(
        [SALES, SUPPORT].map((p) => ({
          ...p,
          description: null,
          icon_url: null,
          skill_count: 0,
          automations:
            opts.ownRunning && p.id === SALES.id
              ? [
                  {
                    id: OWN_AUTOMATION.instance_id,
                    blueprint_id: OWN_AUTOMATION.blueprint_id,
                    display_name: OWN_AUTOMATION.display_name,
                    next_run_at: null,
                    enabled: true,
                    status: "active",
                  },
                ]
              : [],
        }))
      );
    }
    if (url.includes("/api/automations/blocks")) {
      captured.blockQueries.push(url);
      const kind = new URL(url, "http://x").searchParams.get("kind");
      return json(
        kind === "trigger"
          ? [SCHEDULED]
          : kind === "delivery"
            ? [CHAT]
            : kind === "action"
              ? [AI_STEP]
              : []
      );
    }
    if (url.includes("/api/automations/blueprints")) return json([]);
    if (url.includes("/api/automations/deliveries")) return json([]);
    if (url.endsWith("/api/automations/auto-own/runs")) return json([]);
    if (url.endsWith("/api/automations/auto-own/personal-skills")) return json([]);
    if (url.endsWith("/api/automations/auto-own")) return json(OWN_AUTOMATION);
    if (url.endsWith("/api/automations") && method === "POST") {
      captured.createBody = JSON.parse(String(init?.body));
      return json({ ...OWN_AUTOMATION, id: "auto-new", display_name: "Fresh one" });
    }
    if (url.includes("/api/conversations/groups")) return json([]);
    if (url.includes("/api/conversations")) return json([]);
    if (url.includes("/api/automations")) return json([]);
    return json({ detail: "not found" }, 404);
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

function renderChatScreen(captured: Captured, opts: { ownRunning?: boolean } = {}) {
  globalThis.fetch = makeFakeFetch(captured, opts) as unknown as typeof fetch;
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={makeAdapter()}>{children}</PlatformAdapterProvider>;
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

async function openWs() {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
}

async function expandSidebarPersona(name: string) {
  await screen.findAllByText(name);
  const sidebarRow = screen.getAllByText(name).find((el) => el.closest("aside")) as HTMLElement;
  fireEvent.click(sidebarRow);
}

describe("ChatScreen — own automations belong to a persona", () => {
  it("'+ New automation' on a persona's card creates the automation on THAT persona, never asking again", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { createBody: null, blockQueries: [] };
    renderChatScreen(captured);
    await openWs();

    // Support's card, not the first one — proves the card's persona is what
    // is carried, not a default.
    await expandSidebarPersona(SUPPORT.name);
    fireEvent.click(await screen.findByRole("button", { name: /^New automation on / }));

    // The creation screen names the persona (read-only) ...
    expect((await screen.findByTestId("automation-new-persona")).textContent).toBe(
      `on ${SUPPORT.name}`
    );
    await user.click(screen.getByTestId("automation-build-own"));

    // ... and "build your own" lands straight on the name prompt for it: no
    // persona picker in between.
    expect((await screen.findByTestId("automation-create-persona")).textContent).toBe(
      `Runs as ${SUPPORT.name}`
    );
    expect(screen.queryByTestId("automation-persona-picker")).toBeNull();

    await user.type(screen.getByLabelText("Name"), "Fresh one");
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(captured.createBody).not.toBeNull());
    expect(captured.createBody?.persona_id).toBe(SUPPORT.id);
    // The starter step comes from that persona's own catalogue.
    expect(captured.blockQueries.some((u) => u.includes(`persona_id=${SUPPORT.id}`))).toBe(true);
  });

  it("the Automations screen reached from the settings menu asks which persona FIRST", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { createBody: null, blockQueries: [] };
    renderChatScreen(captured);
    await openWs();

    await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
    // The sidebar stays beside the screen and has its own "+ New".
    const panelScreen = await screen.findByTestId("chat-panel-screen");
    await user.click(await within(panelScreen).findByRole("button", { name: "+ New" }));

    const picker = await screen.findByTestId("automation-persona-picker");
    expect(picker.textContent).toContain(SALES.name);
    expect(picker.textContent).toContain(SUPPORT.name);
    expect(captured.createBody).toBeNull();
  });

  it("an OWN automation appears in the card's Running list and opens its detail with the persona read-only", async () => {
    const captured: Captured = { createBody: null, blockQueries: [] };
    renderChatScreen(captured, { ownRunning: true });
    await openWs();

    await expandSidebarPersona(SALES.name);
    fireEvent.click(await screen.findByText("Weekly pipeline"));

    // No delivery yet, so the click-through opens the automation's detail —
    // resolved as the caller's own private automation (not a blueprint
    // instance) and showing the persona it runs as.
    expect((await screen.findByTestId("automation-persona-line")).textContent).toBe(
      `Runs as ${SALES.name}`
    );
  });
});
