/**
 * The composer's `/` skill picker through
 * the real ChatScreen -> useChatSession -> useChatEngine stack; only the
 * global WebSocket and fetch are faked (harness shared in shape with
 * ChatScreen.loadSkill.test.tsx).
 *
 * Typing `/` lists the selected personas' invocable skills (display name,
 * description, the persona it runs under, "brings N extra tools", the
 * restricted marker); arrows + Enter pick one, Escape closes; the pick
 * becomes a chip; the next send carries `skill_id` and the chip clears —
 * one turn only.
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

describe("ChatScreen — the `/` skill picker", () => {
  it("lists only the selected personas' skills, with persona, extra tools and restricted marker", async () => {
    renderChatScreen();
    await openWs();
    await startNewConversationWithSalesOps();
    const ta = await composer();

    fireEvent.change(ta, { target: { value: "/" } });

    const picker = await screen.findByTestId("skill-picker");
    const rows = within(picker).getAllByTestId("skill-picker-row");
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining("Invoice check"),
      expect.stringContaining("Prep account brief"),
    ]);
    expect(rows[0].textContent).toContain("Sales Ops");
    expect(rows[0].textContent).toContain("brings 1 extra tool");
    expect(rows[0].textContent).toContain("restricted");
    expect(rows[0].textContent).toContain("Checks every line of an invoice");
    expect(rows[1].textContent).not.toContain("extra tool");
    expect(within(picker).queryByText("Contract review")).not.toBeInTheDocument();

    // The text after the slash filters.
    fireEvent.change(ta, { target: { value: "/brief" } });
    expect(
      within(screen.getByTestId("skill-picker")).getAllByTestId("skill-picker-row")
    ).toHaveLength(1);

    // A space closes it — it is a message now.
    fireEvent.change(ta, { target: { value: "/brief me" } });
    expect(screen.queryByTestId("skill-picker")).not.toBeInTheDocument();
  });

  it("arrows and Enter pick a skill into a chip; Escape closes the picker", async () => {
    renderChatScreen();
    await openWs();
    await startNewConversationWithSalesOps();
    const ta = await composer();

    fireEvent.change(ta, { target: { value: "/" } });
    fireEvent.keyDown(ta, { key: "Escape" });
    expect(screen.queryByTestId("skill-picker")).not.toBeInTheDocument();

    fireEvent.change(ta, { target: { value: "/p" } });
    expect(screen.getByTestId("skill-picker")).toBeInTheDocument();
    fireEvent.change(ta, { target: { value: "/" } });
    fireEvent.keyDown(ta, { key: "ArrowDown" });
    const rows = within(screen.getByTestId("skill-picker")).getAllByTestId("skill-picker-row");
    expect(rows[1].getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(screen.queryByTestId("skill-picker")).not.toBeInTheDocument();
    expect(ta.value).toBe("");
    const chip = screen.getByTestId("invoked-skill-chip");
    expect(chip.textContent).toContain("Prep account brief");
    expect(chip.textContent).toContain("Sales Ops");
    // Enter picked — it did not send.
    expect((FakeWebSocket.lastInstance as FakeWebSocket).sentFrames).toHaveLength(0);
  });

  it("the send carries skill_id and the chip clears — one turn only", async () => {
    renderChatScreen();
    await openWs();
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    await startNewConversationWithSalesOps();
    const ta = await composer();

    fireEvent.change(ta, { target: { value: "/inv" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Invoice check");

    fireEvent.change(ta, { target: { value: "check INV-42" } });
    await act(async () => {
      screen.getByLabelText("Send").click();
    });

    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].skill_id).toBe(SKILL_INVOICE.id);
    expect(ws.sentFrames[0].message).toBe("check INV-42");
    expect(screen.queryByTestId("invoked-skill-chip")).not.toBeInTheDocument();
  });

  it("the chip's × removes the skill without sending", async () => {
    renderChatScreen();
    await openWs();
    await startNewConversationWithSalesOps();
    const ta = await composer();
    fireEvent.change(ta, { target: { value: "/" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    fireEvent.click(screen.getByLabelText("Remove skill Invoice check"));
    expect(screen.queryByTestId("invoked-skill-chip")).not.toBeInTheDocument();
  });
});
