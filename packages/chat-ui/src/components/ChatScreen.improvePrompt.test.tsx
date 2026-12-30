/**
 * "Improve my prompt" in the employee composer: the button's visibility (feature on, draft has
 * text), one call per click, the panel (reasons, rewrite, Use, Keep mine, Esc), Use and Undo, a
 * late result dropped, the policy's refusal, "already clear" and the failure with Try again.
 *
 * Drives the REAL ChatScreen -> useChatSession -> useChatEngine stack; only the global
 * WebSocket and fetch are faked (harness as in ChatScreen.suggestedPrompt.test.tsx).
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

/** The state of the fake server: whether the feature is on, the calls made, the answer to give. */
const server = {
  enabled: true,
  calls: [] as Record<string, unknown>[],
  answer: (): Promise<Response> => Promise.resolve(new Response("{}", { status: 500 })),
};

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

function makeFakeFetch(personas: unknown[] = [SALES_OPS]) {
  return vi.fn().mockImplementation((input: string | Request | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;

    if (url.includes("/api/prompt-improvement")) {
      server.calls.push(JSON.parse(String(init?.body ?? "{}")));
      return server.answer();
    }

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
          JSON.stringify({
            id: "u1",
            email: "u@test.com",
            display_name: "Test",
            role: "user",
            can_improve_prompt: server.enabled,
          }),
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
  server.enabled = true;
  server.calls = [];
  server.answer = () => json({});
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

const RESULT = {
  blocked: false,
  message: null,
  changes: [{ text: "Said which quarter" }, { text: "Asked for a table" }],
  rewrite: "Summarise the Q3 sales figures in a table.",
};

function improveButton(): HTMLButtonElement {
  return screen.getByRole("button", { name: "Improve my prompt" }) as HTMLButtonElement;
}

async function typeDraft(text = "Summarise the sales figures") {
  fireEvent.change(composer(), { target: { value: text } });
  await waitFor(() => expect(composer().value).toBe(text));
}

async function clickImprove() {
  await act(async () => {
    improveButton().click();
  });
}

describe("ChatScreen — Improve my prompt", () => {
  it("offers the button only with text in the box and only when the feature is on", async () => {
    await boot();
    expect(screen.queryByRole("button", { name: "Improve my prompt" })).toBeNull();
    await typeDraft();
    await waitFor(() => expect(improveButton()).toBeInTheDocument());
    expect(improveButton().getAttribute("title")).toBe("Improve my prompt");
    fireEvent.change(composer(), { target: { value: "   " } });
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Improve my prompt" })).toBeNull()
    );
  });

  it("is not drawn at all when no model list is set", async () => {
    server.enabled = false;
    await boot();
    await typeDraft();
    expect(screen.queryByRole("button", { name: "Improve my prompt" })).toBeNull();
  });

  it("shows the reasons and the rewrite and leaves the draft alone until Use", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft();
    await clickImprove();
    const panel = await screen.findByRole("region", { name: "Suggested prompt" });
    expect(panel).toHaveTextContent("Said which quarter");
    expect(panel).toHaveTextContent("Asked for a table");
    expect(screen.getByTestId("improve-prompt-rewrite")).toHaveTextContent(RESULT.rewrite);
    expect(composer().value).toBe("Summarise the sales figures");
    expect(server.calls).toEqual([
      {
        draft: "Summarise the sales figures",
        persona_ids: [PERSONA_ID],
        files: [],
      },
    ]);
  });

  it("Use puts the rewrite in the composer with Undo, which restores the exact draft", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft("  Summarise the sales figures \n");
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    fireEvent.click(screen.getByRole("button", { name: "Use" }));
    await waitFor(() => expect(composer().value).toBe(RESULT.rewrite));
    expect(screen.queryByTestId("improve-prompt-panel")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(composer().value).toBe("  Summarise the sales figures \n"));
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("sending the rewrite ends the Undo and sends the rewrite, not the draft", async () => {
    server.answer = () => json(RESULT);
    const ws = await boot();
    await typeDraft();
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    fireEvent.click(screen.getByRole("button", { name: "Use" }));
    await waitFor(() => expect(composer().value).toBe(RESULT.rewrite));
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    await act(async () => {
      sendButton().click();
    });
    await waitFor(() => expect(chatFrames(ws)).toHaveLength(1));
    expect(chatFrames(ws)[0].message).toBe(RESULT.rewrite);
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("Keep mine closes the panel and keeps the draft", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft();
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    fireEvent.click(screen.getByRole("button", { name: "Keep mine" }));
    expect(screen.queryByTestId("improve-prompt-panel")).toBeNull();
    expect(composer().value).toBe("Summarise the sales figures");
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("Esc closes the panel", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft();
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("improve-prompt-panel")).toBeNull());
    expect(composer().value).toBe("Summarise the sales figures");
  });

  it("ignores a click while one call runs, and drops a result that arrives after Esc", async () => {
    let release: (r: Response) => void = () => {};
    server.answer = () =>
      new Promise<Response>((resolve) => {
        release = resolve;
      });
    await boot();
    await typeDraft();
    await clickImprove();
    await waitFor(() => expect(improveButton().disabled).toBe(true));
    expect(improveButton().getAttribute("aria-busy")).toBe("true");
    await act(async () => {
      improveButton().click();
    });
    expect(server.calls).toHaveLength(1);
    fireEvent.keyDown(document, { key: "Escape" });
    await act(async () => {
      release(new Response(JSON.stringify(RESULT), { status: 200 }));
    });
    expect(screen.queryByTestId("improve-prompt-panel")).toBeNull();
    expect(composer().value).toBe("Summarise the sales figures");
  });

  it("a later click is a new call on the current draft", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft();
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    fireEvent.click(screen.getByRole("button", { name: "Keep mine" }));
    await typeDraft("Another draft");
    await clickImprove();
    await screen.findByTestId("improve-prompt-panel");
    expect(server.calls.map((c) => c.draft)).toEqual([
      "Summarise the sales figures",
      "Another draft",
    ]);
  });

  it("shows the chat policy's refusal and offers no rewrite for a blocked draft", async () => {
    server.answer = () =>
      json({ blocked: true, message: "That is outside what you may ask here.", changes: [] });
    await boot();
    await typeDraft();
    await clickImprove();
    expect(await screen.findByTestId("improve-prompt-blocked")).toHaveTextContent(
      "That is outside what you may ask here."
    );
    expect(screen.queryByRole("button", { name: "Use" })).toBeNull();
    expect(screen.queryByTestId("improve-prompt-rewrite")).toBeNull();
  });

  it("says so when the draft is already clear", async () => {
    server.answer = () =>
      json({ blocked: false, changes: [], rewrite: "Summarise the sales figures" });
    await boot();
    await typeDraft();
    await clickImprove();
    expect(await screen.findByTestId("improve-prompt-clear")).toHaveTextContent(
      "Your prompt is already clear."
    );
    expect(screen.queryByRole("button", { name: "Use" })).toBeNull();
  });

  it("shows one sentence and Try again when the call fails, and Try again runs it again", async () => {
    server.answer = () => json({ detail: { code: "prompt_improvement_failed" } }, 502);
    await boot();
    await typeDraft();
    await clickImprove();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The prompt could not be improved right now. Try again in a moment."
    );
    server.answer = () => json(RESULT);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByTestId("improve-prompt-rewrite");
    expect(server.calls).toHaveLength(2);
  });

  it("names the refusal when the server says why", async () => {
    server.answer = () =>
      json(
        { detail: { code: "prompt_too_long", message: "This prompt is too long to improve." } },
        409
      );
    await boot();
    await typeDraft();
    await clickImprove();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This prompt is too long to improve."
    );
  });

  it("is reachable by keyboard and named for screen readers", async () => {
    server.answer = () => json(RESULT);
    await boot();
    await typeDraft();
    const button = await screen.findByRole("button", { name: "Improve my prompt" });
    button.focus();
    expect(document.activeElement).toBe(button);
    expect(button.tagName).toBe("BUTTON");
  });
});
