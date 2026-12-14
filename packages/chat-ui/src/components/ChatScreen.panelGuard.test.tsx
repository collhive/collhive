/**
 * Sociable ChatScreen tests for what the screens in the main panel owe the
 * live sidebar beside them: the "Discard changes?" guard in front
 * of an automation composer's draft and an instance's Edit form, and the
 * Running rows that follow a change made on a screen while it is still open.
 * Only the WebSocket and fetch seams are faked.
 */
import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  makeConversation({ id: "a", title: "First one" }),
  makeConversation({ id: "b", title: "Second one" }),
];

const SCHEDULED = {
  id: "block-trigger",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  description: null,
  parameter_schema: {},
};
const WEBHOOK = {
  id: "block-webhook",
  kind: "trigger",
  subtype: "webhook",
  display_name: "Webhook",
  description: null,
  parameter_schema: {},
};
const AI_STEP = {
  id: "block-action",
  kind: "action",
  subtype: "ai_step",
  display_name: "Prep brief",
  description: null,
  parameter_schema: {},
};
const CHAT = {
  id: "block-delivery",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat",
  description: null,
  parameter_schema: {},
};

const GRAPH = {
  steps: [
    { id: "step-trigger", block_id: "block-trigger", role: "trigger", position: 0, params: {} },
    { id: "step-action", block_id: "block-action", role: "action", position: 0, params: {} },
  ],
  edges: [{ id: "e1", from_step_id: "step-trigger", to_step_id: "step-action", outcome_key: null }],
  paths: [],
};

// The caller's own automation (opened in the composer) and an instance of a shared blueprint.
const OWN = {
  id: "own-1",
  instance_id: "own-1",
  blueprint_id: "own-1",
  display_name: "Weekly pipeline",
  enabled: true,
  status: "active",
  persona_id: "p1",
  persona_name: "Sales Ops",
  persona_reachable: true,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  ...GRAPH,
};
const BLUEPRINT = {
  id: "bp-1",
  instance_id: "inst-1",
  blueprint_id: "bp-1",
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: "block-trigger",
      role: "trigger",
      position: 0,
      params: { cron: "0 9 * * *" },
    },
  ],
  edges: [],
  paths: [],
};

// What the server currently holds; a PATCH changes it and the persona list follows.
let ownEnabled = true;
let blueprintEnabled = true;
// Hold (a promise to release) or fail the own-automations list fetch.
let listHold: Promise<void> | null = null;
let listMode: "ok" | "empty" | "fail" = "ok";

function personaRow() {
  return {
    id: "p1",
    name: "Sales Ops",
    description: null,
    icon_url: null,
    skill_count: 0,
    automations: [
      {
        id: BLUEPRINT.instance_id,
        blueprint_id: BLUEPRINT.blueprint_id,
        display_name: BLUEPRINT.display_name,
        next_run_at: blueprintEnabled ? "2026-11-20T09:00:00Z" : null,
        enabled: blueprintEnabled,
        status: "active",
      },
      {
        id: OWN.instance_id,
        blueprint_id: OWN.blueprint_id,
        display_name: OWN.display_name,
        next_run_at: ownEnabled ? "2026-11-20T09:00:00Z" : null,
        enabled: ownEnabled,
        status: "active",
      },
    ],
  };
}

function makeFakeFetch() {
  return vi.fn().mockImplementation((input: string | Request | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = (init?.method ?? "GET").toUpperCase();
    const json = (body: unknown, status = 200) =>
      Promise.resolve(new Response(JSON.stringify(body), { status }));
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
        ...LIST.find((c) => c.id === detail[1]),
        is_monitoring: false,
        messages: [],
        active_turn: null,
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    }
    if (url.includes("/api/conversations/groups"))
      return json([makeGroup({ conversations: LIST })]);
    if (url.includes("/api/conversations")) return json(LIST);
    if (url.includes("/api/skills"))
      return json([
        {
          id: "skill-1",
          name: "book-a-meeting",
          display_name: "Book a meeting",
          description: null,
          persona_ids: ["p1"],
          expects: null,
        },
      ]);
    if (url.includes("/api/personas")) return json([personaRow()]);
    if (url.includes("/api/automations/deliveries")) return json([]);
    if (url.includes("/api/automations/blocks")) {
      const kind = new URL(url, "http://x").searchParams.get("kind");
      const all = [SCHEDULED, WEBHOOK, AI_STEP, CHAT];
      return json(kind ? all.filter((b) => b.kind === kind) : all);
    }
    if (url.endsWith("/api/automations/blueprints"))
      return json([{ id: "bp-1", enableable: true }]);
    if (url.endsWith("/api/automations/blueprints/bp-1/instance")) {
      if (method === "PATCH") {
        blueprintEnabled = JSON.parse(String(init?.body)).enabled ?? blueprintEnabled;
      }
      return json({ ...BLUEPRINT, enabled: blueprintEnabled });
    }
    if (url.endsWith("/runs")) return json([]);
    if (url.endsWith("/personal-skills")) return json([]);
    if (url.endsWith("/api/automations/own-1")) {
      if (method === "PATCH") ownEnabled = JSON.parse(String(init?.body)).enabled ?? ownEnabled;
      return json({ ...OWN, enabled: ownEnabled });
    }
    if (url.endsWith("/api/automations")) {
      const respond = () => {
        if (listMode === "fail") return json({ detail: "boom" }, 500);
        return json(listMode === "empty" ? [] : [{ ...OWN, enabled: ownEnabled }]);
      };
      return listHold ? listHold.then(respond) : respond();
    }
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  ownEnabled = true;
  listHold = null;
  listMode = "ok";
  blueprintEnabled = true;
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
  await waitFor(() => expect(screen.getByText("First one")).toBeTruthy());
  // The persona's card is open for the open conversation: its Running rows are listed.
  await screen.findByRole("button", { name: /^Open automation Daily Digest\b/ });
}

const sidebar = () => screen.getByRole("complementary");
const panel = () => screen.getByTestId("chat-panel-screen");

async function openOwnComposer(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /test/i }));
  await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
  await user.click(await within(panel()).findByRole("button", { name: "Open automation" }));
  await within(panel()).findByText("Prep brief");
}

async function dirtyTheComposer(user: ReturnType<typeof userEvent.setup>) {
  const board = panel();
  await user.click(
    within(board).getByText("Prep brief").closest("[data-automation-board-card]") as Element
  );
  await user.click(within(board).getByRole("button", { name: "+ Trigger" }));
  await user.click(within(board).getByText("Webhook"));
  await within(board).findByText("EDITING");
}

async function openInstanceEdit(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /^Open automation Daily Digest\b/ }));
  await user.click(await within(panel()).findByTestId("automation-edit-button"));
  await within(panel()).findByTestId("automation-params-form");
}

describe("ChatScreen — the guard in front of a composer draft and an Edit form", () => {
  it("a dirty automation composer asks before a sidebar conversation opens: Keep editing stays, Discard goes", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnComposer(user);
    await dirtyTheComposer(user);

    await user.click(within(sidebar()).getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByText("Discard changes?")).toBeNull());
    // Still on the composer, draft intact.
    expect(within(panel()).getByText("EDITING")).toBeTruthy();

    await user.click(within(sidebar()).getByText("Second one"));
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("a skill click on a persona card asks first while a screen is dirty, then loads into the conversation underneath", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnComposer(user);
    await dirtyTheComposer(user);

    const row = () =>
      within(sidebar()).getByRole("button", {
        name: "Use skill Book a meeting in this conversation",
      });
    await user.click(row());
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.queryByTestId("invoked-skill-chip")).toBeNull();
    expect(within(panel()).getByText("EDITING")).toBeTruthy();

    await user.click(row());
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Book a meeting");
    // Focus lands after the chat is shown again (it is hidden while the screen was open).
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox")));
  });

  it("a clean automation composer lets a conversation open without asking", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnComposer(user);

    await user.click(within(sidebar()).getByText("Second one"));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("an instance's Edit form with a changed value asks: Keep editing stays, Discard goes", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openInstanceEdit(user);
    fireEvent.change(within(panel()).getByLabelText("Time"), { target: { value: "10:30" } });

    await user.click(within(sidebar()).getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(within(panel()).getByTestId("automation-params-form")).toBeTruthy();
    expect((within(panel()).getByLabelText("Time") as HTMLInputElement).value).toBe("10:30");

    await user.click(within(sidebar()).getByText("Second one"));
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
  });

  it("an untouched Edit form lets a conversation open without asking", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openInstanceEdit(user);

    await user.click(within(sidebar()).getByText("Second one"));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("Escape on an Edit form with a changed value asks first; an untouched one just cancels", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openInstanceEdit(user);
    fireEvent.keyDown(document, { key: "Escape" });
    // Untouched: the form cancels, the screen stays.
    await waitFor(() => expect(within(panel()).queryByTestId("automation-params-form")).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();

    await user.click(within(panel()).getByTestId("automation-edit-button"));
    fireEvent.change(within(panel()).getByLabelText("Time"), { target: { value: "10:30" } });
    fireEvent.keyDown(document, { key: "Escape" });
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByTestId("chat-panel-screen")).toBeNull());
  });
});

describe("ChatScreen — Edit on an own automation's page opens its composer", () => {
  async function openOwnPageEdit(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: /^Open automation Weekly pipeline\b/ }));
    await user.click(await within(panel()).findByTestId("automation-edit-button"));
    await within(panel()).findByText("Prep brief");
  }

  it("renders the composer for that automation with no list in between", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnPageEdit(user);
    expect(within(panel()).queryByRole("button", { name: "Open automation" })).toBeNull();
    expect(within(panel()).queryByTestId("automation-edit-button")).toBeNull();
  });

  it("never shows the Automations list while the list fetch is pending", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    let release: () => void = () => {};
    listHold = new Promise<void>((r) => {
      release = r;
    });
    try {
      await user.click(screen.getByRole("button", { name: /^Open automation Weekly pipeline\b/ }));
      await user.click(await within(panel()).findByTestId("automation-edit-button"));
      await within(panel()).findByTestId("automation-composer-loading");
      expect(within(panel()).queryByText("Automations")).toBeNull();
      expect(within(panel()).queryByRole("button", { name: "Open automation" })).toBeNull();
      release();
      await within(panel()).findByText("Prep brief");
    } finally {
      release();
      listHold = null;
    }
  });

  it.each([
    "empty",
    "fail",
  ] as const)("a %s list sends Edit back to the automation's page, not a false empty list", async (mode) => {
    const user = userEvent.setup({ delay: null });
    await boot();
    listMode = mode;
    try {
      await user.click(screen.getByRole("button", { name: /^Open automation Weekly pipeline\b/ }));
      await user.click(await within(panel()).findByTestId("automation-edit-button"));
      await within(panel()).findByTestId("automation-edit-button");
      expect(within(panel()).queryByText(/No automations yet/)).toBeNull();
    } finally {
      listMode = "ok";
    }
  });

  it("Escape and the back arrow return to the automation's page", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnPageEdit(user);
    fireEvent.keyDown(document, { key: "Escape" });
    await within(panel()).findByTestId("automation-edit-button");

    await user.click(within(panel()).getByTestId("automation-edit-button"));
    await within(panel()).findByText("Prep brief");
    await user.click(within(panel()).getAllByRole("button", { name: /Weekly pipeline$/ })[0]);
    await within(panel()).findByTestId("automation-edit-button");
  });

  it("a dirty composer asks before Back leaves, and Discard returns to the page", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnPageEdit(user);
    await dirtyTheComposer(user);
    await user.click(within(panel()).getAllByRole("button", { name: /Weekly pipeline$/ })[0]);
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    await within(panel()).findByTestId("automation-edit-button");
  });

  it("a dirty composer asks before a sidebar conversation opens", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openOwnPageEdit(user);
    await dirtyTheComposer(user);
    await user.click(within(sidebar()).getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
  });
});

describe("ChatScreen — the sidebar follows changes made on a screen that is still open", () => {
  it("pausing an instance updates its Running row while the screen stays open", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    const row = () =>
      within(sidebar()).getByRole("button", { name: /^Open automation Daily Digest\b/ });
    expect(row().textContent).not.toContain("paused");

    await user.click(row());
    await user.click(await within(panel()).findByTestId("automation-pause-button"));

    await waitFor(() => expect(row().textContent).toContain("paused"));
    expect(screen.getByTestId("chat-panel-screen")).toBeTruthy();
  });

  it("switching an automation off on the Automations screen updates its Running row", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    const row = () =>
      within(sidebar()).getByRole("button", { name: /^Open automation Weekly pipeline\b/ });
    expect(row().textContent).not.toContain("paused");

    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
    await user.click(await within(panel()).findByRole("switch", { name: "Disable automation" }));

    await waitFor(() => expect(row().textContent).toContain("paused"));
    expect(screen.getByTestId("chat-panel-screen")).toBeTruthy();
  });
});
