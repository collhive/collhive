/**
 * The sidebar dots in the shared chat screen (web and
 * desktop): a row's dot comes from the listing (right after a reload) and is
 * kept live by the user channel; opening a conversation, or a turn ending in
 * the conversation on screen while the page is visible, sends
 * `conversation_seen` (not while the page is hidden); another device's seen
 * clears the dot; created, renamed, titled and deleted conversations sync.
 * Drives the real ChatScreen -> useChatEngine -> sidebar path; only the
 * WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import type { ConversationSummary } from "@collhive/types";
import { act, render, screen, waitFor } from "@testing-library/react";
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
// Personas the fake `/api/personas` lists; with any, LIST is their one persona group.
let PERSONAS: { id: string; name: string }[] = [];
let listFetches = 0;

function makeFakeFetch() {
  return vi.fn().mockImplementation((url: string) => {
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
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && !["groups"].includes(detail[1])) {
      const row = LIST.find((c) => c.id === detail[1]);
      return json({ ...row, is_monitoring: false, messages: [], active_turn: null });
    }
    if (url.includes("/api/conversations/groups")) {
      listFetches += 1;
      if (PERSONAS.length > 0) {
        const [p] = PERSONAS;
        return json([
          makeGroup({
            key: `p:${p.id}`,
            kind: "persona",
            name: p.name,
            persona_ids: [p.id],
            conversations: LIST,
          }),
        ]);
      }
      return json(LIST.length > 0 ? [makeGroup({ conversations: LIST })] : []);
    }
    if (url.includes("/api/conversations")) {
      return json(LIST);
    }
    if (url.endsWith("/api/personas") && PERSONAS.length > 0) {
      return json(
        PERSONAS.map((p) => ({
          ...p,
          description: null,
          icon_url: null,
          skill_count: 0,
          automations: [],
        }))
      );
    }
    if (
      url.includes("/api/skills") ||
      url.includes("/api/personas") ||
      url.includes("/api/automations")
    ) {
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
  // A run leaves its remembered conversation; the next starts clean.
  localStorage.clear();
  LIST = [];
  PERSONAS = [];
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

async function boot(waitForTitle: string) {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitForTitle)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

function dotOf(title: string): string | null {
  const row = screen.getByText(title).closest("button");
  return row?.querySelector(".chat-activity-dot")?.getAttribute("aria-label") ?? null;
}

describe("ChatScreen — the sidebar dots", () => {
  it("shows the dots the listing carries, right after a reload", async () => {
    LIST = [
      makeConversation({ id: "a", title: "Working one", activity: "busy" }),
      makeConversation({ id: "b", title: "Waiting one", activity: "needs_input" }),
      makeConversation({ id: "c", title: "Done one", activity: "ready" }),
      makeConversation({ id: "d", title: "Broken one", activity: "failed" }),
      makeConversation({ id: "e", title: "Stopped one", activity: "stopped" }),
      makeConversation({ id: "f", title: "Quiet one" }),
    ];
    await boot("Quiet one");
    expect(dotOf("Working one")).toBe("Working");
    expect(dotOf("Waiting one")).toBe("Needs your input");
    expect(dotOf("Done one")).toBe("Results ready");
    expect(dotOf("Broken one")).toBe("Failed");
    expect(dotOf("Stopped one")).toBe("Stopped");
    expect(dotOf("Quiet one")).toBeNull();
  });

  it("follows the user channel live: busy, then ready, in a conversation that is not open", async () => {
    // (The first conversation of the list opens by itself.)
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    const ws = await boot("Elsewhere");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "busy" });
    });
    expect(dotOf("Elsewhere")).toBe("Working");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "ready" });
    });
    expect(dotOf("Elsewhere")).toBe("Results ready");
    // Not the open conversation: it was not seen.
    expect(ws.seenFrames().map((f) => f.conversation_id)).not.toContain("a");
  });

  it("the persona's dot aggregates its conversations and follows the user channel", async () => {
    PERSONAS = [{ id: "p1", name: "Sales Ops" }];
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
      makeConversation({ id: "b", title: "Also elsewhere" }),
    ];
    const ws = await boot("Elsewhere");
    expect(screen.queryByRole("img", { name: /conversations?$/ })).toBeNull();
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "ready" });
    });
    expect(screen.getByRole("img", { name: "Results ready — 1 conversation" })).toBeTruthy();
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "b", activity: "busy" });
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "busy" });
    });
    expect(screen.getByRole("img", { name: "Working — 2 conversations" })).toBeTruthy();
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "b", activity: null });
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: null });
    });
    expect(screen.queryByRole("img", { name: /conversations?$/ })).toBeNull();
  });

  it("opening a conversation sends conversation_seen and clears its dot here", async () => {
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Done one", activity: "ready" }),
    ];
    const ws = await boot("Done one");
    expect(dotOf("Done one")).toBe("Results ready");
    await userEvent.click(screen.getByText("Done one"));
    await waitFor(() =>
      expect(ws.seenFrames()).toContainEqual({ type: "conversation_seen", conversation_id: "a" })
    );
    await waitFor(() => expect(dotOf("Done one")).toBeNull());
  });

  it("a turn ending in the open conversation with the page visible is seen at once, with no dot", async () => {
    LIST = [makeConversation({ id: "a", title: "Open one" })];
    const ws = await boot("Open one");
    await userEvent.click(screen.getByText("Open one"));
    await waitFor(() => expect(ws.seenFrames()).toHaveLength(1));

    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "busy" });
    });
    expect(dotOf("Open one")).toBe("Working");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "ready" });
    });
    expect(ws.seenFrames()).toHaveLength(2);
    expect(dotOf("Open one")).toBeNull();
  });

  it("does not send seen for a turn that ends while the page is hidden; it does when it comes back", async () => {
    LIST = [makeConversation({ id: "a", title: "Open one" })];
    const ws = await boot("Open one");
    await userEvent.click(screen.getByText("Open one"));
    await waitFor(() => expect(ws.seenFrames()).toHaveLength(1));

    setVisibility("hidden");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "ready" });
    });
    expect(ws.seenFrames()).toHaveLength(1);
    expect(dotOf("Open one")).toBe("Results ready");

    setVisibility("visible");
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(ws.seenFrames()).toHaveLength(2));
    await waitFor(() => expect(dotOf("Open one")).toBeNull());
  });

  it("does not send seen when a conversation is opened while the page is hidden", async () => {
    setVisibility("hidden");
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Done one", activity: "ready" }),
    ];
    const ws = await boot("Done one");
    await userEvent.click(screen.getByText("Done one"));
    await act(async () => {});
    expect(ws.seenFrames()).toEqual([]);
    expect(dotOf("Done one")).toBe("Results ready");
  });

  it("another device seeing the conversation clears an end dot but not a working one", async () => {
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Done one", activity: "ready" }),
      makeConversation({ id: "b", title: "Busy one", activity: "busy" }),
    ];
    const ws = await boot("Done one");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_seen", conversation_id: "a" });
      ws.triggerFrame({ type: "conversation_seen", conversation_id: "b" });
    });
    expect(dotOf("Done one")).toBeNull();
    expect(dotOf("Busy one")).toBe("Working");
  });

  it("syncs renames, generated titles and deletions from other tabs, and refetches for a new conversation", async () => {
    LIST = [
      makeConversation({ id: "a", title: "First" }),
      makeConversation({ id: "b", title: "Second" }),
    ];
    const ws = await boot("First");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_renamed", conversation_id: "a", title: "Renamed" });
      ws.triggerFrame({
        type: "conversation_title_updated",
        conversation_id: "b",
        title: "Generated",
      });
    });
    expect(screen.getByText("Renamed")).toBeTruthy();
    expect(screen.getByText("Generated")).toBeTruthy();

    await act(async () => {
      ws.triggerFrame({ type: "conversation_deleted", conversation_id: "b" });
    });
    expect(screen.queryByText("Generated")).toBeNull();

    const before = listFetches;
    LIST = [...LIST.filter((c) => c.id !== "b"), makeConversation({ id: "n", title: "Brand new" })];
    await act(async () => {
      ws.triggerFrame({ type: "conversation_added", conversation_id: "n" });
    });
    await waitFor(() => expect(screen.getByText("Brand new")).toBeTruthy());
    expect(listFetches).toBeGreaterThan(before);
  });

  it("reads the list again when the socket comes back, so the dots missed while it was down show", async () => {
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    const ws = await boot("Elsewhere");
    expect(dotOf("Elsewhere")).toBeNull();
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere", activity: "ready" }),
    ];
    await act(async () => {
      ws.onclose?.(new CloseEvent("close", { code: 1006, wasClean: false }));
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBe(ws), { timeout: 8000 });
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });
    await waitFor(() => expect(dotOf("Elsewhere")).toBe("Results ready"));
  });

  it("sees the open conversation whose turn ended while the socket was down (the list says ready)", async () => {
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    const ws = await boot("Elsewhere");
    await waitFor(() => expect(ws.seenFrames()).toHaveLength(1));
    // The end frame is lost with the socket; the server now says ready.
    LIST = [
      makeConversation({ id: "open", title: "Opens first", activity: "ready" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    await act(async () => {
      ws.onclose?.(new CloseEvent("close", { code: 1006, wasClean: false }));
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBe(ws), { timeout: 8000 });
    const reopened = FakeWebSocket.lastInstance as FakeWebSocket;
    await act(async () => {
      reopened.triggerOpen();
    });
    await waitFor(() =>
      expect(reopened.seenFrames()).toContainEqual({
        type: "conversation_seen",
        conversation_id: "open",
      })
    );
    await waitFor(() => expect(dotOf("Opens first")).toBeNull());
  });

  it("does not see it on reconnect while the page is hidden", async () => {
    LIST = [
      makeConversation({ id: "open", title: "Opens first" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    const ws = await boot("Elsewhere");
    await waitFor(() => expect(ws.seenFrames()).toHaveLength(1));
    setVisibility("hidden");
    LIST = [
      makeConversation({ id: "open", title: "Opens first", activity: "ready" }),
      makeConversation({ id: "a", title: "Elsewhere" }),
    ];
    await act(async () => {
      ws.onclose?.(new CloseEvent("close", { code: 1006, wasClean: false }));
    });
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBe(ws), { timeout: 8000 });
    const reopened = FakeWebSocket.lastInstance as FakeWebSocket;
    await act(async () => {
      reopened.triggerOpen();
    });
    await waitFor(() => expect(dotOf("Opens first")).toBe("Results ready"));
    expect(reopened.seenFrames()).toEqual([]);
  });
});
