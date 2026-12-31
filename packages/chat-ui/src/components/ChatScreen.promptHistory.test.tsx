/**
 * The composer's prompt history through the real ChatScreen ->
 * useChatSession -> useChatEngine stack; only the global WebSocket and fetch are faked.
 *
 * The ↑/↓ walk (shell-style, caret on the first/last line only, the `/` picker owning the
 * arrows while open), a recalled prompt's skill chip, and the Ctrl/Cmd+K list (listbox
 * semantics, filter as you type, Enter picks, Escape closes, results announced).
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
  // Frames the ChatScreen -> useChatEngine stack actually sent — used by
  // the mid-conversation test below to assert the real send-turn
  // frame's shape (same pattern as
  // ChatScreen.personaSelection.test.tsx's FakeWebSocket).
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      const frame = JSON.parse(data);
      // The bearer token's first frame is the transport's, not a chat frame.
      if (frame.type !== "auth" && frame.type !== "presence") this.sentFrames.push(frame);
    } catch {
      // ignore malformed
    }
  }
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

const PERSONA_ID = "persona-sales-ops";
const OTHER_PERSONA_ID = "persona-legal";
const SERVER_ID = "server-crm";
// Declares a tool the persona does not attach -> "brings 1 extra tool".
const SKILL_INVOICE = {
  id: "skill-invoice",
  name: "invoice-check",
  display_name: "Invoice check",
  description: "Checks every line of an invoice",
  persona_ids: [PERSONA_ID],
  expects: null,
  restricted: true,
  tools: [
    { mcp_server_id: SERVER_ID, mcp_tool: "lookup", classification: "read_only" },
    { mcp_server_id: "server-erp", mcp_tool: "ledger", classification: "read_only" },
  ],
};
const SKILL_BRIEF = {
  id: "skill-brief",
  name: "prep-brief",
  display_name: "Prep account brief",
  description: null,
  persona_ids: [PERSONA_ID],
  expects: null,
  tools: [],
};
// Offered only by a persona this conversation does not select.
const SKILL_ELSEWHERE = {
  id: "skill-legal",
  name: "contract-review",
  display_name: "Contract review",
  description: null,
  persona_ids: [OTHER_PERSONA_ID],
  expects: null,
  tools: [],
};

const historyCalls: string[] = [];
let holdHistory = false;
let releaseHistory: () => void = () => {};
// Newest first, as the server returns them: the last one ran a skill the persona offers, the
// middle one a skill nobody can invoke any more.
const HISTORY = [
  historyItem("third prompt", null),
  historyItem("second prompt", "skill-gone"),
  historyItem("first prompt", SKILL_INVOICE.id),
];

function historyItem(text: string, skillId: string | null) {
  return {
    message_id: `m-${text}`,
    conversation_id: "c1",
    text,
    persona_id: PERSONA_ID,
    skill_id: skillId,
    sent_at: "2026-12-06T10:00:00Z",
  };
}

function makeFakeFetch(opts: { conversations?: unknown[]; conversationDetail?: unknown } = {}) {
  return vi.fn().mockImplementation((input: string | Request | URL) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;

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
    if (url.includes("/api/conversations/prompt-history")) {
      historyCalls.push(url);
      const q = new URL(url).searchParams.get("q") ?? "";
      const items = HISTORY.filter((h) => h.text.toLowerCase().includes(q.toLowerCase()));
      const respond = () =>
        new Response(JSON.stringify({ items, truncated: false }), { status: 200 });
      if (holdHistory) {
        return new Promise<Response>((resolve) => {
          releaseHistory = () => resolve(respond());
        });
      }
      return Promise.resolve(respond());
    }
    if (url.includes("/api/skills")) {
      return Promise.resolve(
        new Response(JSON.stringify([SKILL_INVOICE, SKILL_BRIEF, SKILL_ELSEWHERE]), {
          status: 200,
        })
      );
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
              skill_count: 2,
              servers: [
                {
                  mcp_server_id: SERVER_ID,
                  display_name: "CRM",
                  tools: [{ name: "lookup", description: null, restricted: false }],
                },
              ],
            },
            {
              id: OTHER_PERSONA_ID,
              name: "Legal",
              description: null,
              icon_url: null,
              skill_count: 1,
            },
          ]),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (/\/api\/conversations\/[^/]+$/.test(url)) {
      return Promise.resolve(
        new Response(JSON.stringify(opts.conversationDetail), { status: 200 })
      );
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(
        new Response(JSON.stringify(opts.conversations ?? []), { status: 200 })
      );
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

function renderChatScreen(opts: { conversations?: unknown[]; conversationDetail?: unknown } = {}) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(opts) as unknown as typeof fetch;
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

async function openWs() {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
}

async function composer(): Promise<HTMLTextAreaElement> {
  return (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
}

async function startNewConversationWithSalesOps() {
  // Two connected personas: nothing is preselected — pick Sales Ops.
  const selector = await screen.findByTestId("persona-selector");
  fireEvent.click(within(selector).getByText("Sales Ops"));
}

describe("ChatScreen — prompt history", () => {
  beforeEach(() => {
    historyCalls.length = 0;
    holdHistory = false;
    // The composer's text is kept per conversation in this browser.
    localStorage.clear();
  });

  async function ready() {
    renderChatScreen();
    await openWs();
    await startNewConversationWithSalesOps();
    return composer();
  }

  it("walks back with ↑, forward with ↓, and ↓ past the newest restores what was typed", async () => {
    const ta = await ready();
    fireEvent.change(ta, { target: { value: "half typed" } });

    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("third prompt"));
    expect(new URL(historyCalls[0]).searchParams.getAll("persona_ids")).toEqual([PERSONA_ID]);
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("second prompt"));
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(ta.value).toBe("third prompt");
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(ta.value).toBe("half typed");
    // Not walking any more: ↓ does nothing (the browser keeps its own behaviour).
    expect(fireEvent.keyDown(ta, { key: "ArrowDown" })).toBe(true);
    expect(historyCalls).toHaveLength(1);
  });

  it("takes ↑ only on the first line and ↓ only on the last", async () => {
    const ta = await ready();
    fireEvent.change(ta, { target: { value: "line one\nline two" } });

    // Caret on line two: ↑ is the textarea's own, and nothing is fetched.
    ta.setSelectionRange(12, 12);
    expect(fireEvent.keyDown(ta, { key: "ArrowUp" })).toBe(true);
    expect(historyCalls).toHaveLength(0);

    // Caret on line one: ↑ goes to the history.
    ta.setSelectionRange(3, 3);
    expect(fireEvent.keyDown(ta, { key: "ArrowUp" })).toBe(false);
    await waitFor(() => expect(ta.value).toBe("third prompt"));
    // Shift or a selection keeps the arrow's own behaviour.
    ta.setSelectionRange(0, 5);
    expect(fireEvent.keyDown(ta, { key: "ArrowUp" })).toBe(true);
    expect(fireEvent.keyDown(ta, { key: "ArrowUp", shiftKey: true })).toBe(true);
  });

  it("leaves ↑/↓ to the `/` picker while it is open", async () => {
    const ta = await ready();
    fireEvent.change(ta, { target: { value: "/" } });
    expect(await screen.findByTestId("skill-picker")).toBeInTheDocument();

    fireEvent.keyDown(ta, { key: "ArrowDown" });
    const rows = within(screen.getByTestId("skill-picker")).getAllByTestId("skill-picker-row");
    expect(rows[1].getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    expect(historyCalls).toHaveLength(0);
    expect(ta.value).toBe("/");
  });

  it("restores a recalled prompt's skill chip only while the skill is still invocable", async () => {
    const ta = await ready();
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("third prompt"));
    expect(screen.queryByTestId("invoked-skill-chip")).not.toBeInTheDocument();
    fireEvent.keyDown(ta, { key: "ArrowUp" }); // ran a skill nobody can invoke now
    await waitFor(() => expect(ta.value).toBe("second prompt"));
    expect(screen.queryByTestId("invoked-skill-chip")).not.toBeInTheDocument();
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("first prompt"));
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Invoice check");
    // Back out of the walk: the chip goes with it.
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(screen.queryByTestId("invoked-skill-chip")).not.toBeInTheDocument();
  });

  it("Ctrl+K opens a searchable listbox: filter, arrows, Enter picks, Escape closes", async () => {
    const ta = await ready();
    expect(fireEvent.keyDown(ta, { key: "k", ctrlKey: true })).toBe(false); // not the browser's own Ctrl+K

    const search = await screen.findByTestId("prompt-history-search");
    expect(document.activeElement).toBe(search);
    const list = screen.getByRole("listbox", { name: "Prompts you sent before" });
    await waitFor(() => expect(within(list).getAllByRole("option")).toHaveLength(3));
    expect(screen.getByTestId("prompt-history-status").textContent).toBe("3 prompts");
    expect(search.getAttribute("aria-controls")).toBe(list.id);
    expect(search.getAttribute("aria-activedescendant")).toBe(
      within(list).getAllByRole("option")[0].id
    );

    fireEvent.keyDown(search, { key: "ArrowDown" });
    expect(within(list).getAllByRole("option")[1].getAttribute("aria-selected")).toBe("true");
    expect(search.getAttribute("aria-activedescendant")).toBe(
      within(list).getAllByRole("option")[1].id
    );

    fireEvent.change(search, { target: { value: "first" } });
    await waitFor(() => expect(within(list).getAllByRole("option")).toHaveLength(1));
    expect(new URL(historyCalls[historyCalls.length - 1]).searchParams.get("q")).toBe("first");
    expect(screen.getByTestId("prompt-history-status").textContent).toBe("1 prompt");

    fireEvent.keyDown(search, { key: "Enter" });
    expect(screen.queryByTestId("prompt-history")).not.toBeInTheDocument();
    expect(ta.value).toBe("first prompt");
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Invoice check");
    expect(document.activeElement).toBe(ta);
    expect((FakeWebSocket.lastInstance as FakeWebSocket).sentFrames).toHaveLength(0);
  });

  it("the history button opens the list; Escape closes it and returns to the composer", async () => {
    const ta = await ready();
    const button = screen.getByRole("button", { name: "Search prompt history" });
    fireEvent.click(button);
    const search = await screen.findByTestId("prompt-history-search");
    await waitFor(() => expect(screen.getAllByTestId("prompt-history-row")).toHaveLength(3));
    expect(button.getAttribute("aria-expanded")).toBe("true");

    fireEvent.change(search, { target: { value: "nothing like this" } });
    await waitFor(() =>
      expect(screen.getByTestId("prompt-history-status").textContent).toBe("No prompt matches.")
    );

    fireEvent.keyDown(search, { key: "Escape" });
    expect(screen.queryByTestId("prompt-history")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(ta);
    expect(ta.value).toBe("");
  });

  it("typing while the first ↑ loads wins: the recalled prompt does not overwrite it", async () => {
    const ta = await ready();
    holdHistory = true;
    fireEvent.change(ta, { target: { value: "half" } });
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(historyCalls).toHaveLength(1));
    fireEvent.change(ta, { target: { value: "half typed more" } });
    await act(async () => releaseHistory());
    await new Promise((r) => setTimeout(r, 20));
    expect(ta.value).toBe("half typed more");
    // A fresh ↑ walks normally afterwards.
    holdHistory = false;
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("third prompt"));
  });

  it("walking ends where the user types: ↑ after an edit starts over from the edited text", async () => {
    const ta = await ready();
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("third prompt"));
    fireEvent.change(ta, { target: { value: "third prompt, edited" } });
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    await waitFor(() => expect(ta.value).toBe("third prompt"));
    // ↓ restores the EDITED text, the new walk's stash.
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    expect(ta.value).toBe("third prompt, edited");
  });

  it("reopening the list shows nothing from the last opening, and no stale announcement", async () => {
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Search prompt history" }));
    await waitFor(() => expect(screen.getAllByTestId("prompt-history-row")).toHaveLength(3));
    fireEvent.keyDown(screen.getByTestId("prompt-history-search"), { key: "Escape" });
    expect(screen.queryByTestId("prompt-history")).not.toBeInTheDocument();

    holdHistory = true;
    fireEvent.click(screen.getByRole("button", { name: "Search prompt history" }));
    const search = await screen.findByTestId("prompt-history-search");
    expect(screen.queryAllByTestId("prompt-history-row")).toHaveLength(0);
    expect(search.getAttribute("aria-activedescendant")).toBeNull();
    expect(screen.getByTestId("prompt-history-status").textContent).toBe("Loading…");
    await waitFor(() => expect(historyCalls.length).toBeGreaterThan(1));
    await act(async () => releaseHistory());
    await waitFor(() => expect(screen.getAllByTestId("prompt-history-row")).toHaveLength(3));
    expect(screen.getByTestId("prompt-history-status").textContent).toBe("3 prompts");
  });
});
