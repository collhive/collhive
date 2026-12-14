/**
 * The next-prompt suggestion in the empty composer. The answer's
 * `response` frame carries `suggested_prompt`; the composer shows it as ghost
 * (placeholder) text with a Tab key hint; Tab or ArrowRight puts it into the
 * field as real text; typing replaces it; accepting never sends; sending
 * clears it; a reload shows the stored one.
 *
 * Drives the REAL ChatScreen -> useChatSession -> useChatEngine stack; only
 * the global WebSocket and fetch are faked (harness as in
 * ChatScreen.composerDuringTurn.test.tsx).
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

async function completeTurn(ws: FakeWebSocket, suggested?: string | null) {
  await act(async () => {
    ws.triggerFrame({ type: "response", content: "all done", suggested_prompt: suggested });
  });
}

const GHOST = "Now draft the follow-up email";

describe("ChatScreen — next-prompt suggestion", () => {
  it("shows the suggestion as ghost text in the empty composer, described for screen readers", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);

    await waitFor(() => expect(composer().placeholder).toBe(GHOST));
    expect(composer().value).toBe("");
    expect(screen.getByTestId("suggestion-key-hint")).toHaveTextContent("Tab");
    const describedBy = composer().getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    expect(document.getElementById(describedBy as string)).toHaveTextContent(
      `Suggested: ${GHOST}. Press Tab to use it, Escape to dismiss.`
    );
  });

  it("shows nothing when the answer carried no suggestion", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, null);

    await waitFor(() => expect(sendButton().disabled).toBe(true));
    expect(composer().placeholder).toBe("Message…");
    expect(composer().getAttribute("aria-describedby")).toBeNull();
    expect(screen.queryByTestId("suggestion-key-hint")).toBeNull();
  });

  it("Tab puts the suggestion into the field as real text and never sends", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    // fireEvent returns false when the handler called preventDefault.
    const notPrevented = fireEvent.keyDown(composer(), { key: "Tab" });
    expect(notPrevented).toBe(false);
    await waitFor(() => expect(composer().value).toBe(GHOST));
    expect(chatFrames(ws)).toHaveLength(1); // still only the first question
    expect(screen.queryByTestId("suggestion-key-hint")).toBeNull();
    expect(composer().getAttribute("aria-describedby")).toBeNull();
    // It is real text now: the employee may send it, but nothing did.
    expect(sendButton().disabled).toBe(false);
  });

  it("ArrowRight in the empty field accepts it too", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    fireEvent.keyDown(composer(), { key: "ArrowRight" });
    await waitFor(() => expect(composer().value).toBe(GHOST));
    expect(chatFrames(ws)).toHaveLength(1);
  });

  it("Shift+Tab and modified arrows leave the field alone", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    expect(fireEvent.keyDown(composer(), { key: "Tab", shiftKey: true })).toBe(true);
    expect(fireEvent.keyDown(composer(), { key: "ArrowRight", ctrlKey: true })).toBe(true);
    expect(composer().value).toBe("");
  });

  it("typing replaces the ghost: it disappears and Tab no longer fills", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    fireEvent.change(composer(), { target: { value: "no, something else" } });
    expect(composer().placeholder).toBe("Message…");
    expect(screen.queryByTestId("suggestion-key-hint")).toBeNull();

    expect(fireEvent.keyDown(composer(), { key: "Tab" })).toBe(true);
    expect(composer().value).toBe("no, something else");

    // Emptying the field brings the ghost back (the offer is still current).
    fireEvent.change(composer(), { target: { value: "" } });
    expect(composer().placeholder).toBe(GHOST);
  });

  it("Enter on the empty composer does nothing", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    await act(async () => {
      fireEvent.keyDown(composer(), { key: "Enter" });
    });
    expect(chatFrames(ws)).toHaveLength(1);
    expect(composer().value).toBe("");
  });

  it("sending clears it: the next turn starts without a ghost", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    fireEvent.keyDown(composer(), { key: "Tab" });
    await waitFor(() => expect(composer().value).toBe(GHOST));
    await act(async () => {
      sendButton().click();
    });
    await waitFor(() => expect(chatFrames(ws)).toHaveLength(2));
    expect(chatFrames(ws)[1].message).toBe(GHOST);

    expect(composer().placeholder).toBe("Message…");
    await completeTurn(ws, null);
    await waitFor(() => expect(sendButton().disabled).toBe(true));
    expect(composer().placeholder).toBe("Message…");
  });

  it("a second Tab after filling is not intercepted (default focus move)", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    expect(fireEvent.keyDown(composer(), { key: "Tab" })).toBe(false);
    await waitFor(() => expect(composer().value).toBe(GHOST));
    expect(fireEvent.keyDown(composer(), { key: "Tab" })).toBe(true);
    expect(composer().value).toBe(GHOST);
  });

  it("Shift+Tab is never intercepted", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    expect(fireEvent.keyDown(composer(), { key: "Tab", shiftKey: true })).toBe(true);
    expect(composer().value).toBe("");
    expect(composer().placeholder).toBe(GHOST);
  });

  it("IME composition does not fill the field", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    expect(fireEvent.keyDown(composer(), { key: "Tab", isComposing: true })).toBe(true);
    expect(fireEvent.keyDown(composer(), { key: "ArrowRight", isComposing: true })).toBe(true);
    expect(composer().value).toBe("");
  });

  it("Escape dismisses the ghost for the rest of the offer, until the next suggestion", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    fireEvent.keyDown(composer(), { key: "Escape" });
    await waitFor(() => expect(composer().placeholder).toBe("Message…"));
    expect(screen.queryByTestId("suggestion-key-hint")).toBeNull();
    expect(composer().getAttribute("aria-describedby")).toBeNull();
    // Tab is no longer taken, and emptying the field does not bring it back.
    expect(fireEvent.keyDown(composer(), { key: "Tab" })).toBe(true);
    fireEvent.change(composer(), { target: { value: "x" } });
    fireEvent.change(composer(), { target: { value: "" } });
    expect(composer().placeholder).toBe("Message…");

    // The next turn's suggestion is a new offer, even with the same text.
    fireEvent.change(composer(), { target: { value: "second question" } });
    await act(async () => {
      sendButton().click();
    });
    await waitFor(() => expect(chatFrames(ws)).toHaveLength(2));
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));
  });

  it("attached files hide the ghost, as on mobile", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, GHOST);
    await waitFor(() => expect(composer().placeholder).toBe(GHOST));

    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File([new Uint8Array([1, 2, 3])], "p.png", { type: "image/png" });
    await act(async () => {
      fireEvent.change(input, { target: { files: [file] } });
    });
    await waitFor(() => expect(composer().placeholder).toBe("Message…"));
    expect(screen.queryByTestId("suggestion-key-hint")).toBeNull();
    expect(fireEvent.keyDown(composer(), { key: "Tab" })).toBe(true);
    expect(composer().value).toBe("");
  });
});
