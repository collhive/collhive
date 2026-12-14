import type { PlatformAdapter } from "@collhive/chat-core";
import {
  getLastConversation,
  NEW_CHAT_REMEMBERED,
  PlatformAdapterProvider,
  setLastConversation,
} from "@collhive/chat-core";
import type { ConversationSummary } from "@collhive/types";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
// Conversation ids whose read answers this status (404 gone, 403 not theirs).
const REFUSED = new Map<string, number>();
// Conversations that exist but are not in the loaded list (older than 50).
const EXTRA = new Set<string>();
// Every conversation id the screen read, in order.
let reads: string[] = [];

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
      reads.push(detail[1]);
      const refused = REFUSED.get(detail[1]);
      if (refused)
        return Promise.resolve(new Response(JSON.stringify({ detail: "no" }), { status: refused }));
      const row =
        LIST.find((c) => c.id === detail[1]) ??
        (EXTRA.has(detail[1]) ? makeConversation({ id: detail[1], title: "Old one" }) : undefined);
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
  REFUSED.clear();
  EXTRA.clear();
  reads = [];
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

/** Boot and wait for the list to be read (a collapsed group shows no titles with nothing open). */
async function bootQuiet() {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(listFetches).toBeGreaterThan(0));
  await act(async () => {});
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

const TWO = () => [
  makeConversation({ id: "a", title: "First one" }),
  makeConversation({ id: "b", title: "Second one" }),
];

const STORE_KEY = "collhive.user-settings";

async function openByTitle(title: string) {
  await userEvent.click(screen.getByText(title));
}

/** The conversation ids the screen told the server it had seen, in order. */
function seen(ws: FakeWebSocket): string[] {
  return ws.seenFrames().map((f) => f.conversation_id as string);
}

describe("ChatScreen - reopen the last conversation", () => {
  it("a first visit with nothing stored opens the most recent conversation", async () => {
    LIST = TWO();
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["a"]));
    expect(reads.at(-1)).toBe("a");
  });

  it("reopens the remembered conversation on mount, never showing the most recent first", async () => {
    LIST = TWO();
    setLastConversation("u1", "b");
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["b"]));
    expect(reads).not.toContain("a");
    expect(getLastConversation("u1")).toBe("b");
  });

  it("a remembered conversation older than the loaded list is fetched directly, not replaced", async () => {
    LIST = TWO();
    EXTRA.add("old-1");
    setLastConversation("u1", "old-1");
    const ws = await bootQuiet();
    await waitFor(() => expect(seen(ws)).toEqual(["old-1"]));
    expect(reads).not.toContain("a");
    expect(getLastConversation("u1")).toBe("old-1");
  });

  it.each([
    404, 403,
  ])("a remembered conversation the server refuses (%i) opens the most recent and is forgotten", async (status) => {
    LIST = TWO();
    REFUSED.set("gone-1", status);
    setLastConversation("u1", "gone-1");
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["a"]));
    expect(getLastConversation("u1")).toBe("a");
    expect(localStorage.getItem(STORE_KEY)).not.toContain("gone-1");
  });

  it("another user's remembered conversation is never restored", async () => {
    LIST = TWO();
    setLastConversation("u2", "b");
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["a"]));
    expect(reads).not.toContain("b");
    expect(getLastConversation("u2")).toBe("b");
  });

  it("a remembered blank New chat reopens New chat", async () => {
    LIST = TWO();
    setLastConversation("u1", NEW_CHAT_REMEMBERED);
    const ws = await bootQuiet();
    await act(async () => {});
    expect(seen(ws)).toEqual([]);
    expect(reads).toEqual([]);
    expect(composer().value).toBe("");
  });

  it("every switch is remembered, and so is New chat, across a reload", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("Second one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("b"));
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    await waitFor(() => expect(getLastConversation("u1")).toBe(NEW_CHAT_REMEMBERED));
    await openByTitle("First one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
    cleanup();
    reads = [];
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["a"]));
  });

  it("a conversation the first send creates is remembered", async () => {
    LIST = TWO();
    setLastConversation("u1", NEW_CHAT_REMEMBERED);
    const ws = await bootQuiet();
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    type("hello");
    await act(async () => {
      (screen.getByLabelText("Send") as HTMLButtonElement).click();
    });
    await waitFor(() => expect(ws.sent.some((f) => "message" in f)).toBe(true));
    await act(async () => {
      ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "fresh-1",
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    });
    await waitFor(() => expect(getLastConversation("u1")).toBe("fresh-1"));
  });

  it("the conversation shown after a delete is remembered", async () => {
    LIST = TWO();
    setLastConversation("u1", "b");
    await boot("Second one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("b"));
    fireEvent.mouseEnter(screen.getByText("Second one"));
    fireEvent.click(screen.getAllByRole("button", { name: "Delete conversation" })[0]);
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Delete/ })
    );
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
  });

  it("deleting the last conversation remembers New chat", async () => {
    LIST = [makeConversation({ id: "a", title: "First one" })];
    await boot("First one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
    fireEvent.mouseEnter(screen.getByText("First one"));
    fireEvent.click(screen.getAllByRole("button", { name: "Delete conversation" })[0]);
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Delete/ })
    );
    await waitFor(() => expect(getLastConversation("u1")).toBe(NEW_CHAT_REMEMBERED));
  });

  it("the header Sign out forgets the remembered conversation", async () => {
    LIST = TWO();
    const onSignOut = vi.fn();
    await boot("Second one", onSignOut);
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
    await userEvent.click(screen.getByTitle("u@test.com"));
    await userEvent.click(await screen.findByText("Sign out"));
    expect(onSignOut).toHaveBeenCalledOnce();
    expect(getLastConversation("u1")).toBeNull();
  });
});

describe("ChatScreen - edge cases", () => {
  it("a delete frame from elsewhere moves to New chat without overwriting another tab's choice", async () => {
    LIST = TWO();
    const ws = await boot("Second one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
    // Another tab of this browser moved to b and stored it.
    setLastConversation("u1", "b");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_deleted", conversation_id: "a" });
    });
    await waitFor(() => expect(screen.getByTestId("persona-selector")).toBeTruthy());
    await act(async () => {});
    expect(getLastConversation("u1")).toBe("b");
  });

  it("a delete frame for the remembered conversation forgets it", async () => {
    LIST = TWO();
    const ws = await boot("Second one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("a"));
    await act(async () => {
      ws.triggerFrame({ type: "conversation_deleted", conversation_id: "a" });
    });
    await waitFor(() => expect(getLastConversation("u1")).toBeNull());
  });

  it("another error on the remembered conversation opens the most recent but keeps the id", async () => {
    LIST = TWO();
    REFUSED.set("old-1", 500);
    setLastConversation("u1", "old-1");
    const ws = await boot("Second one");
    await waitFor(() => expect(seen(ws)).toEqual(["a"]));
    await act(async () => {});
    expect(getLastConversation("u1")).toBe("old-1");
    await openByTitle("Second one");
    await waitFor(() => expect(getLastConversation("u1")).toBe("b"));
  });

  it("a gone remembered conversation is forgotten even when nothing follows (empty list)", async () => {
    LIST = [];
    REFUSED.set("gone-1", 404);
    setLastConversation("u1", "gone-1");
    await bootQuiet();
    await waitFor(() => expect(getLastConversation("u1")).toBeNull());
    expect(reads).toEqual(["gone-1"]);
  });
});
