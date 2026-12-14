/**
 * Sociable, ChatScreen-level tests for the "Teach a skill" nav-destination
 * wiring. Nothing that
 * runs in CI covered this before — the only guard was
 * `apps/web/e2e/teach-a-skill.spec.ts`, which is explicitly NOT
 * wired into `turbo test`/pre-commit/CI (local-only, run by hand).
 *
 * Drives the real ChatScreen -> useChatSession -> useChatEngine ->
 * usePersonas/useSkills stack; only the global WebSocket and fetch are
 * faked (same harness shape as `ChatScreen.loadSkill.test.tsx`).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  triggerFrame(frame: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

const PERSONA_ID = "persona-sales-ops";
const SECOND_PERSONA_ID = "persona-support";

const EXISTING_PERSONAL_SKILL = {
  id: "skill-existing-personal",
  // Only `display_name` is ever rendered — see other tests' own
  // "never the p- slug" assertions; this file doesn't need to repeat that
  // pin, but the fixture still carries a realistic slug.
  name: "p-11112222-existing-personal",
  display_name: "Existing personal skill",
  description: "Something the owner already taught.",
  persona_ids: [PERSONA_ID],
  expects: null,
  personal: true,
  tools: [{ mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" }],
};

const TEACHABLE = [
  {
    mcp_server_id: "srv-crm",
    display_name: "CRM",
    tools: [{ mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" }],
  },
];

const NEW_PERSONAL_SKILL = {
  id: "skill-new-personal",
  name: "p-11112222-brand-new-skill",
  display_name: "Brand new skill",
  description: "Just taught.",
  persona_ids: [PERSONA_ID],
  expects: null,
  personal: true,
  tools: [{ mcp_server_id: "srv-crm", mcp_tool: "accounts.list", classification: "read_only" }],
};

/** Mutable across a test — `GET /api/skills` always reflects whatever this
 * currently holds, so "does the sidebar re-fetch after save/delete" is
 * provable by whether the SIDEBAR reflects a change this array-mutating
 * POST/DELETE handler already made underneath it, not merely by counting
 * mock calls. Reset per test in `beforeEach`. */
let currentSkills: Record<string, unknown>[] = [];
/** Whether a second persona ("Support") is connected too. */
let withSecondPersona = false;

function makeFakeFetch() {
  return vi.fn().mockImplementation((input: string | Request | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = (init?.method ?? "GET").toUpperCase();

    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            detailed_view_mode: "default_off",
            app_display_name: "CollHive",
            welcome_message: null,
            support_email: null,
          }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/skills/teachable-tools")) {
      return Promise.resolve(new Response(JSON.stringify(TEACHABLE), { status: 200 }));
    }
    if (/\/api\/skills\/[^/]+$/.test(url) && method === "DELETE") {
      const id = url.split("/").pop();
      currentSkills = currentSkills.filter((s) => s.id !== id);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (/\/api\/skills\/[^/]+$/.test(url) && method === "PATCH") {
      return Promise.resolve(new Response(JSON.stringify(currentSkills[0] ?? {}), { status: 200 }));
    }
    if (url.endsWith("/api/skills") && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { persona_id?: string };
      const created = { ...NEW_PERSONAL_SKILL, persona_ids: [body.persona_id ?? PERSONA_ID] };
      currentSkills = [...currentSkills, created];
      return Promise.resolve(new Response(JSON.stringify(created), { status: 201 }));
    }
    if (url.endsWith("/api/skills")) {
      return Promise.resolve(new Response(JSON.stringify(currentSkills), { status: 200 }));
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/personas")) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: PERSONA_ID,
              name: "Sales Ops",
              description: null,
              icon_url: null,
              skill_count: currentSkills.length,
            },
            ...(withSecondPersona
              ? [
                  {
                    id: SECOND_PERSONA_ID,
                    name: "Support",
                    description: null,
                    icon_url: null,
                    skill_count: 0,
                  },
                ]
              : []),
          ]),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (/\/api\/conversations\/[^/]+$/.test(url)) {
      return Promise.resolve(new Response(JSON.stringify({}), { status: 200 }));
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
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

function renderChatScreen() {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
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
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  currentSkills = [EXISTING_PERSONAL_SKILL];
  withSecondPersona = false;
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

/** The sidebar's own collapsed persona row — see `ChatScreen.loadSkill.test.tsx`'s
 * identical helper docstring for why this is scoped to `<aside>`. */
async function expandSidebarPersona(name: string) {
  await screen.findAllByText(name);
  // An open card's header now toggles, so only click a row that is collapsed.
  const row = screen.queryByRole("button", { name: `Expand persona ${name}` });
  if (row) fireEvent.click(row);
  else expect(screen.getByRole("button", { name: `Collapse persona ${name}` })).toBeInTheDocument();
}

/** The open card of a persona (several cards can be open at once). */
function openCard(name: string): HTMLElement {
  return screen.getByRole("button", { name: `Collapse persona ${name}` })
    .parentElement as HTMLElement;
}

describe("ChatScreen — Teach a skill in the main panel", () => {
  it('clicking "+ Teach a skill" opens the composer, and "Back to chat" returns to the sidebar', async () => {
    renderChatScreen();
    await openWs();

    await expandSidebarPersona("Sales Ops");
    fireEvent.click(screen.getByRole("button", { name: /^Teach .+ a skill$/ }));

    expect(await screen.findByText("Teach Sales Ops a skill")).toBeInTheDocument();
    // The sidebar stays while the composer is open in the main panel.
    expect(screen.getByText("Personas")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Back to chat"));

    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    expect(screen.queryByText("Teach Sales Ops a skill")).not.toBeInTheDocument();
  });

  it("a taught skill appears under the persona it was taught on, marked 'only you', and in the `/` picker at once", async () => {
    currentSkills = [];
    renderChatScreen();
    await openWs();

    await expandSidebarPersona("Sales Ops");
    expect(screen.queryByText("Brand new skill")).not.toBeInTheDocument();
    // The retired private "My skills" persona is nowhere.
    expect(screen.queryByText("My skills")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Teach .+ a skill$/ }));
    await screen.findByText("via CRM");

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Brand new skill" } });
    fireEvent.click(screen.getByLabelText("Use tool accounts.list"));
    fireEvent.click(screen.getByText("Create skill"));

    // Back on the chat screen once the create + refetch settle: the skill
    // is listed under the SAME card it was taught on, with the marker.
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    await expandSidebarPersona("Sales Ops");
    await waitFor(() => expect(screen.getByText("Brand new skill")).toBeInTheDocument());
    const skillRow = screen.getByText("Brand new skill").closest("div") as HTMLElement;
    expect(within(skillRow).getByLabelText("Only you")).toBeInTheDocument();
    expect(screen.queryByText("My skills")).not.toBeInTheDocument();

    // ...and in the `/` picker of a conversation with that persona selected.
    const ta = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    fireEvent.change(ta, { target: { value: "/" } });
    const picker = await screen.findByTestId("skill-picker");
    const rows = within(picker).getAllByTestId("skill-picker-row");
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain("Brand new skill");
    expect(rows[0].textContent).toContain("Sales Ops");
    expect(
      within(rows[0]).getByLabelText("Private skill: only you can see and use it.")
    ).toHaveTextContent("only you");
  });

  it("after saving a skill taught on a persona that is not the selected one, that persona's card is expanded and lists it", async () => {
    currentSkills = [];
    withSecondPersona = true;
    renderChatScreen();
    await openWs();

    // Sales Ops is the open conversation's persona (expanded by default);
    // teach on Support from its own card.
    fireEvent.click(
      await screen.findByTestId("persona-selector").then((el) => within(el).getByText("Sales Ops"))
    );
    await expandSidebarPersona("Support");
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("Teach Support a skill");
    await screen.findByText("via CRM");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Brand new skill" } });
    fireEvent.click(screen.getByText("Create skill"));

    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    // Support's card is expanded without any click: its skill is listed.
    await waitFor(() => expect(screen.getByText("Brand new skill")).toBeInTheDocument());
    const skillRow = screen.getByText("Brand new skill").closest("div") as HTMLElement;
    expect(within(skillRow).getByLabelText("Only you")).toBeInTheDocument();
    expect(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    ).toBeInTheDocument();
  });

  it("the expand-after-teach override is one-shot: a closed card is not reopened by a new conversation, then New chat", async () => {
    currentSkills = [];
    withSecondPersona = true;
    renderChatScreen();
    await openWs();

    fireEvent.click(within(await screen.findByTestId("persona-selector")).getByText("Sales Ops"));
    await expandSidebarPersona("Support");
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("via CRM");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Brand new skill" } });
    fireEvent.click(screen.getByText("Create skill"));
    await waitFor(() => expect(screen.getByText("Brand new skill")).toBeInTheDocument());
    // The user closes Support's card themselves.
    fireEvent.click(screen.getByRole("button", { name: "Collapse persona Support" }));
    expect(screen.queryByText("Brand new skill")).not.toBeInTheDocument();

    // The first message creates a conversation under Sales Ops: the sidebar
    // follows that conversation's persona (it is added to the open cards),
    // not the stale teach override, which must not reopen Support.
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-new",
        personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
      });
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Teach .+ a skill$/ })).toBeInTheDocument()
    ); // Sales Ops' card
    expect(screen.queryByText("Brand new skill")).not.toBeInTheDocument();

    // New chat: nothing is selected, so no card is forced open for Support.
    fireEvent.click(screen.getByText("+ New"));
    expect(screen.queryByText("Brand new skill")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Expand persona Support" })).toBeInTheDocument();
  });

  it("a selection change in the composer adds the selection's persona to the open cards", async () => {
    currentSkills = [];
    withSecondPersona = true;
    renderChatScreen();
    await openWs();

    const selector = await screen.findByTestId("persona-selector");
    fireEvent.click(within(selector).getByText("Sales Ops"));
    await expandSidebarPersona("Support");
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("via CRM");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Brand new skill" } });
    fireEvent.click(screen.getByText("Create skill"));
    await waitFor(() => expect(screen.getByText("Brand new skill")).toBeInTheDocument());

    // Adding Support to the selection changes it: the selection's first
    // persona (Sales Ops) is added to the open cards; Support's stays open
    // (following the selection never closes a card).
    fireEvent.click(within(screen.getByTestId("persona-selector")).getByText("Support"));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).toBeInTheDocument()
    );
    expect(screen.getByText("Brand new skill")).toBeInTheDocument();
  });

  it("a successful delete re-fetches the skill list, so the deleted skill disappears from the sidebar", async () => {
    renderChatScreen();
    await openWs();

    await expandSidebarPersona("Sales Ops");
    await waitFor(() => expect(screen.getByText("Existing personal skill")).toBeInTheDocument());

    const skillRow = screen.getByText("Existing personal skill");
    fireEvent.mouseEnter(skillRow.closest("div") as HTMLElement);
    fireEvent.click(await screen.findByLabelText("Edit skill Existing personal skill"));

    expect(await screen.findByText('Edit "Existing personal skill"')).toBeInTheDocument();
    fireEvent.click(screen.getByText("Delete skill"));
    fireEvent.click(within(await screen.findByRole("dialog")).getByText("Delete"));

    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    await expandSidebarPersona("Sales Ops");

    await waitFor(() =>
      expect(screen.queryByText("Existing personal skill")).not.toBeInTheDocument()
    );
  });
});

describe("ChatScreen — open Workforce cards survive screens opening in the main panel and the sidebar collapsing", () => {
  async function openBoth() {
    withSecondPersona = true;
    renderChatScreen();
    await openWs();
    await expandSidebarPersona("Sales Ops");
    await expandSidebarPersona("Support");
    expect(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse persona Support" })).toBeInTheDocument();
  }
  const bothOpen = () => {
    expect(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse persona Support" })).toBeInTheDocument();
  };

  it("Teach a skill then Back to chat keeps both cards open", async () => {
    await openBoth();
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("Teach Support a skill");
    fireEvent.click(screen.getByText("Back to chat"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    bothOpen();
  });

  it("saving a skill taught on Support keeps both cards open", async () => {
    await openBoth();
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("via CRM");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Brand new skill" } });
    fireEvent.click(screen.getByText("Create skill"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    bothOpen();
  });

  it("+ New automation then back keeps both cards open", async () => {
    await openBoth();
    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^New automation on / })
    );
    await screen.findByText("Back to chat");
    bothOpen();
    fireEvent.click(screen.getByText("Back to chat"));
    await waitFor(() => expect(screen.queryByText("Back to chat")).not.toBeInTheDocument());
    bothOpen();
  });

  it("collapsing and re-expanding the sidebar keeps both cards open", async () => {
    await openBoth();
    fireEvent.click(screen.getByTitle("Collapse sidebar"));
    await waitFor(() => expect(screen.queryByText("Personas")).not.toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Expand sidebar"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    bothOpen();
  });

  it("a closed home card stays closed across those round trips", async () => {
    withSecondPersona = true;
    renderChatScreen();
    await openWs();
    await expandSidebarPersona("Support");
    // The first message creates a conversation under Sales Ops: its card is the new target.
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-new",
        personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
      });
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Collapse persona Sales Ops" })).toBeInTheDocument()
    );
    fireEvent.click(screen.getByRole("button", { name: "Collapse persona Sales Ops" }));

    fireEvent.click(
      within(openCard("Support")).getByRole("button", { name: /^Teach .+ a skill$/ })
    );
    await screen.findByText("Teach Support a skill");
    fireEvent.click(screen.getByText("Back to chat"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Collapse sidebar"));
    fireEvent.click(await screen.findByTitle("Expand sidebar"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse persona Support" })).toBeInTheDocument();
  });

  it("a closed target card stays closed when the sidebar remounts with the target unchanged", async () => {
    renderChatScreen();
    await openWs();
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "conversation_created",
        conversation_id: "conv-new",
        personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
      });
    });
    fireEvent.click(await screen.findByRole("button", { name: "Collapse persona Sales Ops" }));
    fireEvent.click(screen.getByTitle("Collapse sidebar"));
    fireEvent.click(await screen.findByTitle("Expand sidebar"));
    await waitFor(() => expect(screen.getByText("Personas")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Expand persona Sales Ops" })).toBeInTheDocument();
  });
});
