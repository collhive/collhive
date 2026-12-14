/**
 * Decisions 2026-12-06 - a pending question
 * card is scrolled into view and its CONTAINER focused when its conversation opens
 * (never the Approve button: a stray Enter must not approve a tool), and on a live
 * pause only when focus is not in the composer or another editable field. Neither
 * move leaves the thread unpinned. Real ChatScreen -> useChatSession -> hydrateTurns
 * path; only the WebSocket and fetch are faked, and the scroller's metrics are
 * stubbed (jsdom has no layout) like useStickToBottom.test.tsx does.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { clearConversationCache, PlatformAdapterProvider } from "@collhive/chat-core";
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
  prompts() {
    return this.sent.filter((f) => "message" in f);
  }
}

type Msg = Record<string, unknown>;

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  extra: Msg = {}
): Msg {
  return {
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
    retry: null,
    ...extra,
  };
}

const CONFIRM = {
  request_id: "claim-1",
  tool: "transfer",
  server: "Inventory",
  arguments: [{ name: "to", value: "savings", truncated: false }],
  more_arguments: 0,
};
const PAUSED = {
  status: "paused",
  wait_reason: "tool_confirm",
  turn_id: "srv-turn-1",
  user_message_id: "m-1",
  question: null,
  choice: null,
  confirm: CONFIRM,
};
const RUNNING = {
  status: "running",
  wait_reason: null,
  turn_id: "srv-turn-1",
  user_message_id: "m-1",
  question: null,
  choice: null,
  confirm: null,
};

let LIST: ConversationSummary[] = [];
let SERVER: Record<string, { messages: Msg[]; active_turn?: unknown }> = {};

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
    if (detail && detail[1] !== "groups") {
      const id = detail[1];
      const row = LIST.find((c) => c.id === id);
      const s = SERVER[id] ?? { messages: [] };
      return json({
        ...row,
        is_monitoring: false,
        messages: s.messages,
        active_turn: s.active_turn ?? null,
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    }
    if (url.includes("/api/conversations/groups")) {
      return json(LIST.length > 0 ? [makeGroup({ conversations: LIST })] : []);
    }
    if (url.includes("/api/conversations")) return json(LIST);
    if (url.includes("/api/personas")) {
      return json([
        { id: "p1", name: "Sales Ops", description: null, icon_url: null, skill_count: 0 },
      ]);
    }
    if (url.includes("/api/skills") || url.includes("/api/automations")) return json([]);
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;
let metrics: { scrollHeight: number; clientHeight: number; top: number };
let intoView: ReturnType<typeof vi.fn>;

/** Give the thread a scroller's metrics: scrollTop clamped like a real one. */
function stubThread() {
  const el = screen.getByTestId("message-thread");
  metrics = { scrollHeight: 1000, clientHeight: 400, top: 600 };
  Object.defineProperty(el, "scrollHeight", {
    configurable: true,
    get: () => metrics.scrollHeight,
  });
  Object.defineProperty(el, "clientHeight", {
    configurable: true,
    get: () => metrics.clientHeight,
  });
  Object.defineProperty(el, "scrollTop", {
    configurable: true,
    get: () => metrics.top,
    set: (v: number) => {
      metrics.top = Math.max(0, Math.min(v, metrics.scrollHeight - metrics.clientHeight));
    },
  });
  return el;
}

beforeEach(() => {
  localStorage.clear();
  clearConversationCache();
  LIST = [
    makeConversation({ id: "a", title: "First one" }),
    makeConversation({ id: "b", title: "Needs you", activity: "needs_input" }),
  ];
  SERVER = {
    a: { messages: [message(1, "user", "question A"), message(2, "assistant", "answer A")] },
    b: { messages: [message(1, "user", "ship 40 units to the depot")], active_turn: PAUSED },
  };
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  // A real scrollIntoView on a card that is up the thread moves the scroller UP.
  intoView = vi.fn(() => {
    const el = screen.getByTestId("message-thread");
    metrics.top = 300;
    el.dispatchEvent(new Event("scroll"));
  });
  window.HTMLElement.prototype.scrollIntoView =
    intoView as unknown as typeof Element.prototype.scrollIntoView;
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

async function boot(): Promise<FakeWebSocket> {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText("Needs you")).toBeTruthy());
  await waitFor(() => expect(screen.getByText("answer A")).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

describe("ChatScreen - a pending question card takes focus", () => {
  it("opening a needs_input conversation focuses the card container, not Approve", async () => {
    await boot();
    stubThread();
    await userEvent.click(screen.getByText("Needs you"));
    const card = await screen.findByTestId("tool-confirm-prompt");
    await waitFor(() => expect(card).toHaveFocus());
    expect(screen.getByRole("button", { name: "Approve" })).not.toHaveFocus();
    expect(card).toHaveAttribute("tabindex", "-1");
    // A screen reader reads the heading first: the card is a group named by it.
    expect(screen.getByRole("group", { name: /./ })).toBe(card);
    // The browser's own scroll is off; the thread brings the card into view itself.
    expect(intoView).toHaveBeenCalled();
  });

  it("a stray Enter on the focused card approves nothing", async () => {
    const ws = await boot();
    await userEvent.click(screen.getByText("Needs you"));
    const card = await screen.findByTestId("tool-confirm-prompt");
    await waitFor(() => expect(card).toHaveFocus());
    await userEvent.keyboard("{Enter}");
    expect(ws.sent.filter((f) => f.type === "tool_confirm_reply")).toEqual([]);
  });

  it("leaves a thread that was at the end pinned", async () => {
    await boot();
    const thread = stubThread();
    await userEvent.click(screen.getByText("Needs you"));
    const card = await screen.findByTestId("tool-confirm-prompt");
    await waitFor(() => expect(card).toHaveFocus());
    // scrollIntoView moved the scroller up (see beforeEach); the thread went back to the end.
    expect(intoView).toHaveBeenCalled();
    expect(metrics.top).toBe(metrics.scrollHeight - metrics.clientHeight);
    // Pinned: content that grows afterwards is followed to the new end.
    metrics.scrollHeight = 1200;
    act(() => {
      thread.dispatchEvent(new Event("scroll"));
    });
    expect(metrics.top).toBe(800);
  });

  describe("switching conversations", () => {
    it("leaving a conversation with a pending card keeps focus on the row that was clicked", async () => {
      LIST = [
        makeConversation({ id: "a", title: "Needs you", activity: "needs_input" }),
        makeConversation({ id: "b", title: "Plain one" }),
      ];
      SERVER = {
        a: { messages: [message(1, "user", "ship 40 units to the depot")], active_turn: PAUSED },
        b: { messages: [message(1, "user", "question B"), message(2, "assistant", "answer B")] },
      };
      render(
        <PlatformAdapterProvider adapter={makeAdapter()}>
          <ChatScreen onSignOut={vi.fn()} />
        </PlatformAdapterProvider>
      );
      await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
      await act(async () => {
        FakeWebSocket.lastInstance?.triggerOpen();
      });
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
      const row = screen.getByText("Plain one").closest("button") as HTMLElement;
      await userEvent.click(row);
      const calls = intoView.mock.calls.length;
      await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
      await act(async () => {});
      expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
      expect(row).toHaveFocus();
      expect(intoView.mock.calls.length).toBe(calls);
    });

    it("a paused conversation opened from a plain one is focused even with the composer focused", async () => {
      await boot();
      const composer = screen.getByRole("textbox");
      const row = screen.getByText("Needs you").closest("button") as HTMLElement;
      composer.focus();
      await act(async () => {
        row.click();
      });
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
    });

    it("a cached paint with no card, then a fresh read with one, still counts as an open", async () => {
      // B is plain the first time it is opened, so its cached paint has no card.
      SERVER.b = { messages: [message(1, "user", "ship 40 units to the depot")] };
      await boot();
      await userEvent.click(screen.getByText("Needs you"));
      await waitFor(() => expect(screen.getByText("ship 40 units to the depot")).toBeTruthy());
      await userEvent.click(screen.getByText("First one"));
      await waitFor(() => expect(screen.getByText("answer A")).toBeTruthy());
      // Meanwhile it paused; it is opened again with the composer holding focus.
      SERVER.b = {
        messages: [message(1, "user", "ship 40 units to the depot")],
        active_turn: PAUSED,
      };
      const composer = screen.getByRole("textbox");
      const row = screen.getByText("Needs you").closest("button") as HTMLElement;
      composer.focus();
      await act(async () => {
        row.click();
      });
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
    });
  });

  it("a failed read followed by a send does not leave the conversation 'just opened' (the next pause is live)", async () => {
    // B's read fails (uncached), so its fresh read never lands.
    const realFetch = globalThis.fetch;
    globalThis.fetch = vi.fn((url: string, init?: RequestInit) => {
      if (/\/api\/conversations\/b$/.test(url)) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "boom" }), { status: 500 }));
      }
      return (realFetch as typeof fetch)(url, init);
    }) as unknown as typeof fetch;
    const ws = await boot();
    await userEvent.click(screen.getByText("Needs you"));
    await act(async () => {});
    const composer = screen.getByRole("textbox") as HTMLTextAreaElement;
    await userEvent.type(composer, "hello");
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(ws.prompts().length).toBeGreaterThan(0));
    composer.focus();
    await act(async () => {
      ws.triggerFrame({
        type: "tool_confirm_prompt",
        request_id: "claim-9",
        tool: "transfer",
        server: "Inventory",
        arguments: [],
      });
    });
    expect(screen.getByTestId("tool-confirm-prompt")).toBeInTheDocument();
    expect(composer).toHaveFocus();
  });

  describe("reopening a paused conversation already viewed this session", () => {
    async function visitThenLeave() {
      await boot();
      await userEvent.click(screen.getByText("Needs you"));
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
      await userEvent.click(screen.getByText("First one"));
      await waitFor(() => expect(screen.getByText("answer A")).toBeTruthy());
      expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
    }

    it("focuses the card of a reopened (cached) conversation with focus on the clicked row", async () => {
      await visitThenLeave();
      const row = screen.getByText("Needs you").closest("button") as HTMLElement;
      await userEvent.click(row);
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
    });

    it("focuses the card of a reopened (cached) conversation with the composer focused", async () => {
      await visitThenLeave();
      const composer = screen.getByRole("textbox");
      const row = screen.getByText("Needs you").closest("button") as HTMLElement;
      composer.focus();
      await act(async () => {
        row.click();
      });
      const card = await screen.findByTestId("tool-confirm-prompt");
      await waitFor(() => expect(card).toHaveFocus());
    });
  });

  describe("a live pause", () => {
    async function openRunning(): Promise<FakeWebSocket> {
      SERVER.b = {
        messages: [message(1, "user", "ship 40 units to the depot")],
        active_turn: RUNNING,
      };
      const ws = await boot();
      await userEvent.click(screen.getByText("Needs you"));
      await waitFor(() => expect(screen.getByText("ship 40 units to the depot")).toBeTruthy());
      expect(screen.queryByTestId("tool-confirm-prompt")).toBeNull();
      return ws;
    }
    async function pause(ws: FakeWebSocket) {
      await act(async () => {
        ws.triggerFrame({
          type: "tool_confirm_prompt",
          turn_id: "srv-turn-1",
          request_id: "claim-1",
          tool: "transfer",
          server: "Inventory",
          arguments: [{ name: "to", value: "savings", truncated: false }],
        });
      });
    }

    it("does not move focus out of the composer", async () => {
      const ws = await openRunning();
      const composer = screen.getByRole("textbox");
      composer.focus();
      await pause(ws);
      expect(screen.getByTestId("tool-confirm-prompt")).toBeInTheDocument();
      expect(composer).toHaveFocus();
    });

    it("does not move focus out of another editable field", async () => {
      const ws = await openRunning();
      const other = document.createElement("input");
      document.body.appendChild(other);
      other.focus();
      await pause(ws);
      expect(other).toHaveFocus();
      other.remove();
    });

    it("does not take focus off a sidebar row button", async () => {
      const ws = await openRunning();
      const row = screen.getByText("First one").closest("button") as HTMLElement;
      row.focus();
      expect(row).toHaveFocus();
      await pause(ws);
      expect(screen.getByTestId("tool-confirm-prompt")).toBeInTheDocument();
      expect(row).toHaveFocus();
    });

    it("focuses the card when focus is on the page body", async () => {
      const ws = await openRunning();
      (document.activeElement as HTMLElement | null)?.blur();
      expect(document.activeElement).toBe(document.body);
      await pause(ws);
      await waitFor(() => expect(screen.getByTestId("tool-confirm-prompt")).toHaveFocus());
      expect(screen.getByRole("button", { name: "Approve" })).not.toHaveFocus();
    });
  });
});
