/**
 * The composer's text is kept per conversation in the local
 * user settings, so it survives a switch and a reload in this browser. New chat
 * has its own entry; a send clears the entry of the conversation it was sent
 * in; a deleted conversation's entry is dropped; empty text removes it.
 * Drives the real ChatScreen -> useChatEngine stack; only the WebSocket and
 * fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { getComposerText, PlatformAdapterProvider } from "@collhive/chat-core";
import type { ConversationSummary } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeConversation, makeGroup } from "../testing/conversationGroups";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  readonly sent: Record<string, unknown>[] = [];
  constructor(readonly url: string) {
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
  seenFrames() {
    return this.sent.filter((f) => f.type === "conversation_seen");
  }
}

let LIST: ConversationSummary[] = [];
let listFetches = 0;

function makeFakeFetch() {
  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const json = (body: unknown) =>
      Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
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
    if (init?.method === "DELETE") {
      if (url.includes("/api/conversations/groups/")) {
        const ids = LIST.map((c) => c.id);
        LIST = [];
        return json({ deleted_count: ids.length, deleted_ids: ids });
      }
      const gone = url.match(/\/api\/conversations\/([^/?]+)$/)?.[1];
      LIST = LIST.filter((c) => c.id !== gone);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && !["groups"].includes(detail[1])) {
      const row = LIST.find((c) => c.id === detail[1]);
      return json({
        ...row,
        is_monitoring: false,
        messages: [],
        active_turn: null,
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    }
    if (url.includes("/api/conversations/groups")) {
      listFetches += 1;
      return json(LIST.length > 0 ? [makeGroup({ conversations: LIST })] : []);
    }
    if (url.includes("/api/conversations")) {
      return json(LIST);
    }
    if (url.includes("/api/skills")) {
      return json([
        {
          id: "s1",
          name: "book",
          display_name: "Book a meeting",
          description: null,
          persona_ids: ["p1"],
          expects: null,
        },
      ]);
    }
    if (url.includes("/api/personas")) {
      return json([
        { id: "p1", name: "Sales Ops", description: null, icon_url: null, skill_count: 1 },
      ]);
    }
    if (url.includes("/api/automations")) {
      return json([]);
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

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  LIST = [];
  listFetches = 0;
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  setVisibility("visible");
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
  // biome-ignore lint/suspicious/noExplicitAny: undo the test's own override
  delete (document as any).visibilityState;
});

async function boot(waitForTitle: string, onSignOut: () => void = vi.fn()) {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={onSignOut} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitForTitle)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

function composer(): HTMLTextAreaElement {
  return document.querySelector("textarea") as HTMLTextAreaElement;
}

function type(text: string) {
  fireEvent.change(composer(), { target: { value: text } });
}

const TWO = () => [
  makeConversation({ id: "a", title: "First one" }),
  makeConversation({ id: "b", title: "Second one" }),
];

async function openByTitle(title: string) {
  await userEvent.click(screen.getByText(title));
}

describe("ChatScreen — the composer text is kept per conversation (part 1)", () => {
  it("keeps each conversation's text across a switch", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("draft for a");
    await openByTitle("Second one");
    await waitFor(() => expect(composer().value).toBe(""));
    type("draft for b");
    await openByTitle("First one");
    await waitFor(() => expect(composer().value).toBe("draft for a"));
    await openByTitle("Second one");
    await waitFor(() => expect(composer().value).toBe("draft for b"));
  });

  it("is still there after a reload (a fresh mount)", async () => {
    LIST = TWO();
    const first = await boot("Second one");
    await openByTitle("Second one");
    type("unsent thought");
    expect(first).toBeTruthy();
    cleanup();

    await boot("Second one");
    await openByTitle("Second one");
    await waitFor(() => expect(composer().value).toBe("unsent thought"));
  });

  it("keeps text left in New chat for the next New chat, apart from any conversation", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("in a");
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    await waitFor(() => expect(composer().value).toBe(""));
    type("new chat words");
    await openByTitle("Second one");
    await waitFor(() => expect(composer().value).toBe(""));
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    await waitFor(() => expect(composer().value).toBe("new chat words"));
    await openByTitle("First one");
    await waitFor(() => expect(composer().value).toBe("in a"));
  });

  it("a send clears that conversation's entry", async () => {
    LIST = TWO();
    const ws = await boot("Second one");
    await openByTitle("First one");
    type("to send");
    expect(getComposerText("a")).toBe("to send");
    await act(async () => {
      (screen.getByLabelText("Send") as HTMLButtonElement).click();
    });
    await waitFor(() => expect(ws.sent.some((f) => "message" in f)).toBe(true));
    expect(composer().value).toBe("");
    expect(getComposerText("a")).toBe("");
    expect(localStorage.getItem("collhive.user-settings")).not.toContain("composerText");
  });

  it("empty text removes the entry", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("something");
    expect(getComposerText("a")).toBe("something");
    type("");
    expect(JSON.parse(localStorage.getItem("collhive.user-settings") ?? "{}")).not.toHaveProperty(
      "composerText"
    );
  });

  it("drops the entry of a conversation that was deleted", async () => {
    LIST = TWO();
    const ws = await boot("Second one");
    await openByTitle("First one");
    type("for a");
    await openByTitle("Second one");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_deleted", conversation_id: "a" });
    });
    expect(getComposerText("a")).toBe("");
  });

  it("Load skill clears New chat for the skill and leaves the conversation being left untouched", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("keep for a");
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    type("old new chat text");

    // No conversation is open: the click starts a new chat for the skill.
    fireEvent.click(
      await screen.findByRole("button", { name: "Start a new chat with skill Book a meeting" })
    );

    await waitFor(() => expect(screen.getByTestId("invoked-skill-chip")).toBeTruthy());
    expect(composer().value).toBe("");
    expect(getComposerText("a")).toBe("keep for a");
    expect(getComposerText(null)).toBe("");
  });

  it("Load skill into an open conversation with that persona keeps its composer text", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("keep for a");

    fireEvent.click(
      await screen.findByRole("button", { name: "Use skill Book a meeting in this conversation" })
    );

    await waitFor(() => expect(screen.getByTestId("invoked-skill-chip")).toBeTruthy());
    expect(composer().value).toBe("keep for a");
    expect(getComposerText("a")).toBe("keep for a");
  });

  it("deleting a conversation from the sidebar drops its entry", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("for a");
    await openByTitle("Second one");
    type("for b");
    fireEvent.mouseEnter(screen.getByText("First one"));
    fireEvent.click(screen.getAllByRole("button", { name: "Delete conversation" })[0]);
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Delete/ })
    );
    await waitFor(() => expect(getComposerText("a")).toBe(""));
    expect(getComposerText("b")).toBe("for b");
  });

  it("deleting a whole group drops the entries of every conversation it removed", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    type("for a");
    await openByTitle("Second one");
    type("for b");
    await userEvent.click(screen.getByRole("button", { name: /Delete all conversations in/ }));
    const dialog = screen.getByRole("dialog");
    await userEvent.type(within(dialog).getByPlaceholderText("Type DELETE"), "DELETE");
    await userEvent.click(within(dialog).getByRole("button", { name: "Delete all" }));
    await waitFor(() => expect(getComposerText("a")).toBe(""));
    expect(getComposerText("b")).toBe("");
  });

  it("the header Sign out clears the user's kept text, then signs out", async () => {
    LIST = TWO();
    const onSignOut = vi.fn();
    await boot("Second one", onSignOut);
    await openByTitle("First one");
    type("unsent");
    expect(getComposerText("a")).toBe("unsent");
    await userEvent.click(screen.getByTitle("u@test.com"));
    await userEvent.click(await screen.findByText("Sign out"));
    expect(onSignOut).toHaveBeenCalledOnce();
    expect(getComposerText("a")).toBe("");
    expect(localStorage.getItem("collhive.user-settings") ?? "").not.toContain("unsent");
  });

  it("a stored value does not change the first render (hydration)", async () => {
    LIST = TWO();
    localStorage.setItem(
      "collhive.user-settings",
      JSON.stringify({ composerText: { u1: { a: "stored", __new_chat__: "stored new" } } })
    );
    const html = renderToString(
      <PlatformAdapterProvider adapter={makeAdapter()}>
        <ChatScreen onSignOut={vi.fn()} />
      </PlatformAdapterProvider>
    );
    expect(html).not.toContain("stored");
  });
});
