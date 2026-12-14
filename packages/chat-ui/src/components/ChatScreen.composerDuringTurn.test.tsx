/**
 * The composer textarea stays typable while a turn is in flight
 * (only sending is held back), Enter mid-turn neither sends nor is swallowed,
 * and a completed turn hands focus (caret at the end) back to the textarea
 * without stealing it from anywhere else the user put it.
 *
 * Drives the REAL ChatScreen -> useChatSession -> useChatEngine stack; only
 * the global WebSocket and fetch are faked (harness shape as in
 * ChatScreen.personaSelection.test.tsx).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      // ignore malformed
    }
  }
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

// ---------------------------------------------------------------------------
// Fake fetch
// ---------------------------------------------------------------------------

const PERSONA_ID = "persona-sales-ops";

const SALES_OPS = {
  id: PERSONA_ID,
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 2,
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

function makeFakeFetch(personas: unknown[] = [SALES_OPS]) {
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
    // Sidebar's Workforce section — no skills needed for
    // this test's assertions, an empty list keeps the mock realistic.
    if (url.includes("/api/skills")) {
      return Promise.resolve(new Response(JSON.stringify([SKILL_BRIEF]), { status: 200 }));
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
      return Promise.resolve(new Response(JSON.stringify(personas), { status: 200 }));
    }
    // No conversations exist yet — the picker's start state is what mounts.
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

function makeAdapter(): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    // A real consent window stays open until the employee finishes with it.
    openOAuthPopup: (_url) => new Promise(() => {}),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
  };
}

function renderChatScreen(personas?: unknown[]) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(personas) as unknown as typeof fetch;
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

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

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

function composer(): HTMLTextAreaElement {
  return document.querySelector("textarea") as HTMLTextAreaElement;
}

function sendButton(): HTMLButtonElement {
  return screen.getByLabelText("Send") as HTMLButtonElement;
}

function chatFrames(ws: FakeWebSocket) {
  return ws.sentFrames.filter((f) => "message" in f);
}

/** Boots the app with the one persona pre-selected and the socket open. */
async function boot() {
  renderChatScreen();
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Collapse persona Sales Ops", expanded: true })
    ).toBeInTheDocument()
  );
  return ws;
}

/** Sends one message and leaves its turn pending. */
async function startTurn(ws: FakeWebSocket, text = "first question") {
  fireEvent.change(composer(), { target: { value: text } });
  await act(async () => {
    sendButton().click();
  });
  await waitFor(() => expect(chatFrames(ws)).toHaveLength(1));
}

async function completeTurn(ws: FakeWebSocket) {
  await act(async () => {
    ws.triggerFrame({ type: "response", content: "all done" });
  });
}

describe("ChatScreen — composer during a turn", () => {
  it("before the socket opens the textarea is still disabled", async () => {
    renderChatScreen();
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    expect(composer().disabled).toBe(true);
  });

  it("mid-turn the textarea accepts and shows input while send stays disabled", async () => {
    const ws = await boot();
    await startTurn(ws);

    expect(composer().disabled).toBe(false);
    expect(composer().placeholder).toBe("Message…");
    fireEvent.change(composer(), { target: { value: "next question" } });
    expect(composer().value).toBe("next question");
    expect(sendButton().disabled).toBe(true);

    await completeTurn(ws);
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    expect(composer().value).toBe("next question");
  });

  it("plain Enter mid-turn is ignored (no send, no line break); Enter after completion sends", async () => {
    const ws = await boot();
    await startTurn(ws);
    fireEvent.change(composer(), { target: { value: "next question" } });

    // fireEvent returns false when the handler called preventDefault.
    const notPrevented = fireEvent.keyDown(composer(), { key: "Enter" });
    expect(notPrevented).toBe(false);
    expect(chatFrames(ws)).toHaveLength(1);

    await completeTurn(ws);
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    await act(async () => {
      fireEvent.keyDown(composer(), { key: "Enter" });
    });
    await waitFor(() => expect(chatFrames(ws)).toHaveLength(2));
    expect(chatFrames(ws)[1].message).toBe("next question");
  });

  it("on completion focus lands in the textarea with the caret at the end", async () => {
    const ws = await boot();
    await startTurn(ws);
    fireEvent.change(composer(), { target: { value: "draft typed mid-turn" } });
    // Focus sits on the page body (nothing chosen) when the turn completes.
    composer().blur();
    expect(document.activeElement).toBe(document.body);

    await completeTurn(ws);

    await waitFor(() => expect(document.activeElement).toBe(composer()));
    expect(composer().selectionStart).toBe("draft typed mid-turn".length);
    expect(composer().selectionEnd).toBe("draft typed mid-turn".length);
  });

  it("on completion focus is not stolen from elsewhere on the page", async () => {
    const ws = await boot();
    await startTurn(ws);
    const elsewhere = document.createElement("button");
    document.body.appendChild(elsewhere);
    elsewhere.focus();

    await completeTurn(ws);
    // Let the requestAnimationFrame the completion schedules run.
    await act(async () => {
      await new Promise((r) => requestAnimationFrame(() => r(null)));
    });

    expect(document.activeElement).toBe(elsewhere);
    elsewhere.remove();
  });

  it("on completion a caret the user already has in the box is left where it is", async () => {
    const ws = await boot();
    await startTurn(ws);
    fireEvent.change(composer(), { target: { value: "edit me please" } });
    composer().focus();
    composer().setSelectionRange(2, 2);

    await completeTurn(ws);
    await act(async () => {
      await new Promise((r) => requestAnimationFrame(() => r(null)));
    });

    expect(document.activeElement).toBe(composer());
    expect(composer().selectionStart).toBe(2);
  });

  it.each([
    [
      "needs_consent",
      {
        type: "needs_consent",
        mcp_server_id: "srv-1",
        mcp_server_name: "CRM",
        reason: "initial",
        authorize_url: "http://localhost:8000/oauth/authorize",
      },
    ],
    [
      "needs_credential",
      {
        type: "needs_credential",
        mcp_server_id: "srv-1",
        mcp_server_name: "CRM",
        credential_scheme: "bearer",
      },
    ],
  ])("stays typable while the turn is paused on %s, with send disabled and plain Enter ignored", async (_name, frame) => {
    const ws = await boot();
    await startTurn(ws);
    await act(async () => {
      ws.triggerFrame(frame);
    });

    fireEvent.change(composer(), { target: { value: "typed during the pause" } });
    expect(composer().disabled).toBe(false);
    expect(composer().value).toBe("typed during the pause");
    expect(sendButton().disabled).toBe(true);
    const notPrevented = fireEvent.keyDown(composer(), { key: "Enter" });
    expect(notPrevented).toBe(false);
    expect(chatFrames(ws)).toHaveLength(1);
  });

  it("an error frame completing the turn also returns focus to the textarea", async () => {
    const ws = await boot();
    await startTurn(ws);
    composer().blur();
    expect(document.activeElement).toBe(document.body);

    await act(async () => {
      ws.triggerFrame({ type: "error", detail: "boom", retryable: false });
    });

    await waitFor(() => expect(document.activeElement).toBe(composer()));
  });

  it("Shift+Enter mid-turn is not prevented, so it still adds a line break", async () => {
    const ws = await boot();
    await startTurn(ws);

    const notPrevented = fireEvent.keyDown(composer(), { key: "Enter", shiftKey: true });
    expect(notPrevented).toBe(true);
    expect(chatFrames(ws)).toHaveLength(1);
  });

  it("Enter in the `/` picker mid-turn still picks the skill", async () => {
    const ws = await boot();
    await startTurn(ws);

    fireEvent.change(composer(), { target: { value: "/brief" } });
    await screen.findByTestId("skill-picker");
    const notPrevented = fireEvent.keyDown(composer(), { key: "Enter" });

    expect(notPrevented).toBe(false);
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Prep account brief");
    expect(screen.queryByTestId("skill-picker")).not.toBeInTheDocument();
    expect(chatFrames(ws)).toHaveLength(1);
  });
});
