/**
 * The composer's text field grows with the draft up to its 120px
 * cap, then scrolls. It re-measures on every change of the text (typed or
 * filled in by code), an empty field stays one line whatever its ghost
 * suggestion holds, and send returns it to one line.
 *
 * jsdom has no layout, so `scrollHeight` is faked from the text's line count
 * (20px a line + 16px of padding); the component's own measuring logic runs for
 * real through ChatScreen -> useChatSession -> useChatEngine.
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

const LINE = 20;
const PAD = 16;

beforeEach(() => {
  localStorage.clear();
  Object.defineProperty(HTMLTextAreaElement.prototype, "scrollHeight", {
    configurable: true,
    get(this: HTMLTextAreaElement) {
      // An empty field with a long placeholder still reports a tall box in
      // some browsers: the component must not trust it.
      const lines = this.value === "" ? 5 : this.value.split("\n").length;
      const content = lines * LINE + PAD;
      // A real browser never reports less than the box it is in (clientHeight)
      // unless the height is "auto": a stale explicit height keeps the old size.
      const h = this.style.height;
      const fixed = h !== "" && h !== "auto" ? Number.parseFloat(h) : 0;
      return Math.max(content, fixed);
    },
  });
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  // biome-ignore lint/suspicious/noExplicitAny: undo the test's own override
  delete (HTMLTextAreaElement.prototype as any).scrollHeight;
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

const heightOf = (el: HTMLTextAreaElement) => el.style.height;

describe("ChatScreen — the composer grows with the draft", () => {
  it("starts one line, grows as lines are typed, and shrinks as they are removed", async () => {
    await boot();
    expect(heightOf(composer())).toBe("");

    fireEvent.change(composer(), { target: { value: "one\ntwo\nthree" } });
    expect(heightOf(composer())).toBe(`${3 * LINE + PAD}px`);

    fireEvent.change(composer(), { target: { value: "one\ntwo" } });
    expect(heightOf(composer())).toBe(`${2 * LINE + PAD}px`);
  });

  it("caps at 120px of content (138px box) and scrolls past it", async () => {
    await boot();
    const many = Array.from({ length: 12 }, (_, i) => `line ${i}`).join("\n");
    fireEvent.change(composer(), { target: { value: many } });
    expect(composer().style.maxHeight).toBe("138px");
    expect(composer().style.overflowY).toBe("auto");
    expect(composer().style.boxSizing).toBe("border-box");
  });

  it("shrinks again when lines are deleted but some remain", async () => {
    await boot();
    fireEvent.change(composer(), { target: { value: "a\nb\nc\nd" } });
    expect(heightOf(composer())).toBe(`${4 * LINE + PAD}px`);
    fireEvent.change(composer(), { target: { value: "a\nb" } });
    expect(heightOf(composer())).toBe(`${2 * LINE + PAD}px`);
  });

  it("keeps the caret in view past the cap: scrolls to the end when the caret is there, else keeps its place", async () => {
    await boot();
    let top = 0;
    Object.defineProperty(composer(), "scrollTop", {
      configurable: true,
      get: () => top,
      set: (v: number) => {
        top = v;
      },
    });
    const many = Array.from({ length: 12 }, (_, i) => `line ${i}`).join("\n");
    composer().focus();
    fireEvent.change(composer(), { target: { value: many } });
    composer().setSelectionRange(many.length, many.length);
    fireEvent.change(composer(), { target: { value: `${many}\nmore` } });
    expect(top).toBe(13 * LINE + PAD); // the scrollHeight: the end

    // Not the field the caret is in: the place it was is kept.
    top = 50;
    composer().blur();
    fireEvent.change(composer(), { target: { value: `${many}\nmore!` } });
    expect(top).toBe(50);
  });

  it("grows on a programmatic fill too: accepting the suggestion with Tab", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, "Draft it\nand then\nsummarise it");
    await waitFor(() => expect(composer().placeholder).toContain("Draft it"));
    expect(heightOf(composer())).toBe("");

    fireEvent.keyDown(composer(), { key: "Tab" });
    await waitFor(() => expect(composer().value).toBe("Draft it\nand then\nsummarise it"));
    expect(heightOf(composer())).toBe(`${3 * LINE + PAD}px`);
  });

  it("an empty field showing a long ghost suggestion stays one line", async () => {
    const ws = await boot();
    await startTurn(ws);
    await completeTurn(ws, `${GHOST} ${"and more words ".repeat(30)}`);
    await waitFor(() => expect(composer().placeholder).toContain(GHOST));
    expect(composer().value).toBe("");
    expect(heightOf(composer())).toBe("");
  });

  it("goes back to one line on send", async () => {
    const ws = await boot();
    fireEvent.change(composer(), { target: { value: "a\nb\nc\nd" } });
    expect(heightOf(composer())).toBe(`${4 * LINE + PAD}px`);

    await act(async () => {
      sendButton().click();
    });
    await waitFor(() => expect(chatFrames(ws)).toHaveLength(1));
    expect(composer().value).toBe("");
    expect(heightOf(composer())).toBe("");
  });

  it("keeps the thread at its end while the field grows", async () => {
    await boot();
    const thread = screen.getByTestId("message-thread");
    // Pinned: scrolled to the end of a 1000px thread in a 400px view.
    Object.defineProperty(thread, "scrollHeight", { configurable: true, value: 1000 });
    Object.defineProperty(thread, "clientHeight", { configurable: true, value: 400 });
    thread.scrollTop = 600;
    fireEvent.change(composer(), { target: { value: "a\nb\nc" } });
    expect(thread.scrollTop).toBe(1000);

    // Scrolled up reading history: left alone.
    thread.scrollTop = 100;
    fireEvent.change(composer(), { target: { value: "a\nb\nc\nd" } });
    expect(thread.scrollTop).toBe(100);
  });
});
