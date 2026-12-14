/**
 * Sociable, ChatScreen-level test of the live refresh after the chat skill
 * tools: a turn's closing frame carries `skills_changed`, and the
 * persona card's Skills list and the `/` picker show the new skill with no
 * reload and no chip.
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
  send(_data: string) {
    this.sent.push(JSON.parse(_data));
  }
  readonly sent: Record<string, unknown>[] = [];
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

let skillListFetches = 0;

describe("ChatScreen — live skills refresh after the chat skill tools", () => {
  it("a response with skills_changed updates the card's Skills list and the / picker, with no reload", async () => {
    currentSkills = [];
    skillListFetches = 0;
    renderChatScreen();
    const baseFetch = globalThis.fetch;
    globalThis.fetch = ((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.endsWith("/api/skills") && (init?.method ?? "GET") === "GET") skillListFetches += 1;
      return baseFetch(input, init);
    }) as typeof fetch;
    await openWs();

    await expandSidebarPersona("Sales Ops");
    await waitFor(() => expect(screen.getByText("No skills yet.")).toBeInTheDocument());
    const initialFetches = skillListFetches;

    const ta = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    fireEvent.change(ta, { target: { value: "teach yourself a weekly digest skill" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() => expect(FakeWebSocket.lastInstance?.sent.length).toBeGreaterThan(0));

    // The skill tool wrote it; the closing frame says so.
    currentSkills = [NEW_PERSONAL_SKILL];
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "response",
        content: "I taught Sales Ops a new skill.",
        skills_changed: true,
      });
    });

    await waitFor(() => expect(screen.getByText("Brand new skill")).toBeInTheDocument());
    expect(skillListFetches).toBeGreaterThan(initialFetches);
    expect(screen.queryByText("No skills yet.")).not.toBeInTheDocument();

    const next = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    fireEvent.change(next, { target: { value: "/" } });
    const picker = await screen.findByTestId("skill-picker");
    const rows = within(picker).getAllByTestId("skill-picker-row");
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain("Brand new skill");
  });

  it("an ordinary response does not refetch the skills", async () => {
    currentSkills = [];
    skillListFetches = 0;
    renderChatScreen();
    const baseFetch = globalThis.fetch;
    globalThis.fetch = ((input: string | Request | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.endsWith("/api/skills") && (init?.method ?? "GET") === "GET") skillListFetches += 1;
      return baseFetch(input, init);
    }) as typeof fetch;
    await openWs();
    await expandSidebarPersona("Sales Ops");
    await waitFor(() => expect(screen.getByText("No skills yet.")).toBeInTheDocument());
    const initialFetches = skillListFetches;

    const ta = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    fireEvent.change(ta, { target: { value: "hello" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() => expect(FakeWebSocket.lastInstance?.sent.length).toBeGreaterThan(0));
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({ type: "response", content: "Hi." });
    });
    await screen.findByText("Hi.");
    expect(skillListFetches).toBe(initialFetches);
  });
});
