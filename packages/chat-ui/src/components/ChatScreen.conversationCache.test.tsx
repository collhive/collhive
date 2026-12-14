/**
 * Switching back to a conversation already opened in this session
 * paints what was loaded at once (no "Loading conversation…"), re-reads the
 * whole conversation once in the background and swaps the result in, and holds
 * Send until that read lands. Drives the real ChatScreen -> useChatSession ->
 * useConversation -> hydrateTurns path; only the WebSocket and fetch are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import {
  cacheConversationDetail,
  clearConversationCache,
  PlatformAdapterProvider,
  peekCachedConversation,
} from "@collhive/chat-core";
import type { ConversationDetail, ConversationSummary } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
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

type Held = { id: string; release: () => void; fail: () => void };

let LIST: ConversationSummary[] = [];
/** What the server would answer for each conversation right now. */
let SERVER: Record<string, { messages: Msg[]; active_turn?: unknown }> = {};
/** getConversation calls, in order, by id. */
let detailCalls: string[] = [];
/** Ids whose read is held until the test releases (or fails) it. */
let hold = new Set<string>();
let held: Held[] = [];
/** Reads of an id that fail (500) before it answers, by id. */
let failures = new Map<string, number>();
/** Ids whose every read answers with this status (a final refusal). */
let failStatus = new Map<string, number>();

function detailBody(id: string) {
  const row = LIST.find((c) => c.id === id);
  const s = SERVER[id] ?? { messages: [] };
  return {
    ...row,
    is_monitoring: false,
    messages: s.messages,
    active_turn: s.active_turn ?? null,
    personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
  };
}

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
      const gone = url.match(/\/api\/conversations\/([^/?]+)$/)?.[1];
      LIST = LIST.filter((c) => c.id !== gone);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && detail[1] !== "groups") {
      const id = detail[1];
      detailCalls.push(id);
      const final = failStatus.get(id);
      if (final) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "gone" }), { status: final }));
      }
      const left = failures.get(id) ?? 0;
      if (left > 0) {
        failures.set(id, left - 1);
        return Promise.resolve(new Response(JSON.stringify({ detail: "boom" }), { status: 500 }));
      }
      if (hold.has(id)) {
        return new Promise<Response>((resolve) => {
          held.push({
            id,
            release: () => resolve(new Response(JSON.stringify(detailBody(id)), { status: 200 })),
            fail: () => resolve(new Response(JSON.stringify({ detail: "boom" }), { status: 500 })),
          });
        });
      }
      return json(detailBody(id));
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

async function releaseAll() {
  await act(async () => {
    for (const h of held) h.release();
  });
}

async function failAll() {
  await act(async () => {
    for (const h of held) h.fail();
  });
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  clearConversationCache();
  LIST = [
    makeConversation({ id: "a", title: "First one" }),
    makeConversation({ id: "b", title: "Second one" }),
  ];
  SERVER = {
    a: { messages: [message(1, "user", "question A"), message(2, "assistant", "answer A")] },
    b: { messages: [message(1, "user", "question B"), message(2, "assistant", "answer B")] },
  };
  detailCalls = [];
  hold = new Set();
  held = [];
  failures = new Map();
  failStatus = new Map();
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

/** Boot on conversation A (auto-selected: the first in the list), fully loaded. */
async function boot(waitFor_ = "answer A") {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitFor_)).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

const open = (title: string) => userEvent.click(screen.getByText(title));
const composer = () => document.querySelector("textarea") as HTMLTextAreaElement;
const sendButton = () => screen.getByLabelText("Send") as HTMLButtonElement;
const calls = (id: string) => detailCalls.filter((c) => c === id).length;

/** A -> B -> A with A's second read held: the state a cache hit is in. */
async function backToAHeld() {
  const ws = await boot();
  await open("Second one");
  await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
  hold.add("a");
  await open("First one");
  return ws;
}

describe("ChatScreen - a conversation opened before paints from the cache", () => {
  it("paints at once with no loading text, and reads the conversation exactly once more", async () => {
    await backToAHeld();
    expect(screen.getByText("answer A")).toBeTruthy();
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    expect(screen.queryByText("answer B")).toBeNull();
    await waitFor(() => expect(calls("a")).toBe(2));
    await releaseAll();
    expect(calls("a")).toBe(2);
    expect(screen.getByText("answer A")).toBeTruthy();
  });

  it("a conversation never opened still shows the loading state, as before", async () => {
    await boot();
    hold.add("b");
    await open("Second one");
    expect(await screen.findByText("Loading conversation…")).toBeTruthy();
    expect(screen.queryByText("answer B")).toBeNull();
    await releaseAll();
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
  });

  it("the fresh read replaces the paint: a reply added server-side appears", async () => {
    await backToAHeld();
    SERVER.a.messages = [
      ...SERVER.a.messages,
      message(3, "user", "question A2"),
      message(4, "assistant", "answer A2"),
    ];
    expect(screen.queryByText("answer A2")).toBeNull();
    await releaseAll();
    await waitFor(() => expect(screen.getByText("answer A2")).toBeTruthy());
    expect(screen.getByText("answer A")).toBeTruthy();
  });

  it("a reply that finished live while the conversation was open is there on return", async () => {
    const ws = await boot();
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "live question" } });
    });
    await act(async () => sendButton().click());
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "live answer" });
    });
    await waitFor(() => expect(screen.getByText("live answer")).toBeTruthy());
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    // The server read has not landed (and would not hold the reply yet either).
    expect(screen.getByText("live answer")).toBeTruthy();
    expect(screen.queryByText("Loading conversation…")).toBeNull();
  });

  it("the latest-message-only fields come from the fresh read, not the stale paint", async () => {
    SERVER.a.messages = [
      message(1, "user", "question A"),
      message(2, "assistant", "answer A", { suggested_prompt: "Stale suggestion" }),
    ];
    await boot();
    expect(composer().placeholder).toBe("Stale suggestion");
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    SERVER.a.messages = [
      message(1, "user", "question A"),
      message(2, "assistant", "answer A"),
      message(3, "user", "question A2"),
      message(4, "assistant", "answer A2", { suggested_prompt: "Fresh suggestion" }),
    ];
    await releaseAll();
    await waitFor(() => expect(composer().placeholder).toBe("Fresh suggestion"));
  });

  it("a stale Retry does not survive the fresh read", async () => {
    SERVER.a.messages = [
      message(1, "user", "question A", { retry: { allowed: true, wrote_tools: [] } }),
      message(2, "assistant", "failed A", { is_error: true }),
    ];
    await boot("failed A");
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    SERVER.a.messages = [
      message(1, "user", "question A"),
      message(2, "assistant", "failed A", { is_error: true }),
      message(3, "user", "question A2"),
      message(4, "assistant", "answer A2"),
    ];
    await releaseAll();
    await waitFor(() => expect(screen.getByText("answer A2")).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});

describe("ChatScreen - Send is held until the fresh read lands", () => {
  it("disables Send, ignores Enter and keeps the text until the read resolves", async () => {
    const ws = await backToAHeld();
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "typed while waiting" } });
    });
    expect(composer().disabled).toBe(false);
    expect(sendButton().disabled).toBe(true);
    expect(sendButton()).toHaveAccessibleDescription(/refreshing/i);
    fireEvent.keyDown(composer(), { key: "Enter" });
    expect(ws.prompts()).toHaveLength(0);
    expect(composer().value).toBe("typed while waiting");

    await releaseAll();
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    expect(composer().value).toBe("typed while waiting");
    fireEvent.keyDown(composer(), { key: "Enter" });
    await waitFor(() => expect(ws.prompts()).toHaveLength(1));
  });

  it("a Retry on the painted conversation is held too", async () => {
    SERVER.a.messages = [
      message(1, "user", "question A", { retry: { allowed: true, wrote_tools: [] } }),
      message(2, "assistant", "failed A", { is_error: true }),
    ];
    await boot("failed A");
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    expect((screen.getByRole("button", { name: "Retry" }) as HTMLButtonElement).disabled).toBe(
      true
    );
    await releaseAll();
    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Retry" }) as HTMLButtonElement).disabled).toBe(
        false
      )
    );
  });

  it("a failed re-read keeps the paint and keeps Send held", async () => {
    await backToAHeld();
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "typed" } });
    });
    await failAll();
    expect(screen.getByText("answer A")).toBeTruthy();
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    // With text in the composer, a disabled Send can only be the hold.
    expect(composer().value).toBe("typed");
    expect(sendButton().disabled).toBe(true);
  });

  it("a conversation opened for the first time is not held", async () => {
    const ws = await boot();
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "hello" } });
    });
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    await act(async () => sendButton().click());
    expect(ws.prompts()).toHaveLength(1);
  });
});

describe("ChatScreen - what a cache hit must not do", () => {
  it("does not reattach to a cached active_turn before the fresh read", async () => {
    SERVER.a.active_turn = { status: "running", turn_id: "t1", user_message_id: "m-1" };
    SERVER.a.messages = [message(1, "user", "question A")];
    await boot("question A");
    await waitFor(() => expect(screen.getByTestId("stop-turn")).toBeTruthy());
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    expect(screen.queryByTestId("stop-turn")).toBeNull();
    // The fresh read says it is still running: it reattaches now, once.
    await releaseAll();
    await waitFor(() => expect(screen.getByTestId("stop-turn")).toBeTruthy());
  });

  it("a cached active_turn that has ended server-side never shows as running", async () => {
    SERVER.a.active_turn = { status: "running", turn_id: "t1", user_message_id: "m-1" };
    SERVER.a.messages = [message(1, "user", "question A")];
    await boot("question A");
    await waitFor(() => expect(screen.getByTestId("stop-turn")).toBeTruthy());
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    SERVER.a = { messages: [message(1, "user", "question A"), message(2, "assistant", "done A")] };
    await releaseAll();
    await waitFor(() => expect(screen.getByText("done A")).toBeTruthy());
    expect(screen.queryByTestId("stop-turn")).toBeNull();
  });

  it("a deleted conversation is not painted from the cache", async () => {
    const ws = await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    await act(async () => {
      ws.triggerFrame({ type: "conversation_deleted", conversation_id: "a" });
    });
    // The server has no conversation a any more; if it is opened again (a stale
    // link) it is read afresh, never painted.
    LIST = LIST.filter((c) => c.id !== "a");
    SERVER.a = { messages: [message(1, "user", "other"), message(2, "assistant", "NEW A")] };
    LIST = [makeConversation({ id: "a", title: "First one" }), ...LIST];
    hold.add("a");
    await act(async () => {
      ws.triggerFrame({ type: "conversation_added", conversation_id: "a" });
    });
    await open("First one");
    expect(screen.queryByText("answer A")).toBeNull();
    expect(await screen.findByText("Loading conversation…")).toBeTruthy();
  });

  it("a conversation this session just created is never painted from the cache over its live turn", async () => {
    cacheConversationDetail({
      ...detailBody("fresh-1"),
      id: "fresh-1",
      messages: [message(1, "user", "OLD CACHED"), message(2, "assistant", "OLD CACHED ANSWER")],
    } as unknown as ConversationDetail);
    const ws = await boot();
    await userEvent.click(screen.getByRole("button", { name: "+ New" }));
    await waitFor(() => expect(screen.queryByText("answer A")).toBeNull());
    const card = (await screen.findAllByRole("button", { name: /Sales Ops/ })).find((el) =>
      el.hasAttribute("aria-pressed")
    ) as HTMLElement;
    if (card.getAttribute("aria-pressed") !== "true") await userEvent.click(card);
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "first words" } });
    });
    await act(async () => sendButton().click());
    const readsBefore = detailCalls.length;
    await act(async () => {
      ws.triggerFrame({
        type: "conversation_created",
        conversation_id: "fresh-1",
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    });
    expect(screen.queryByText("OLD CACHED ANSWER")).toBeNull();
    expect(screen.getByText("first words")).toBeTruthy();
    expect(detailCalls.slice(readsBefore)).not.toContain("fresh-1");
  });
});

describe("ChatScreen - a failed re-read is retried by itself", () => {
  it("a failed read, then a success on the automatic retry, releases Send without leaving", async () => {
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    failures.set("a", 1);
    await open("First one");
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "waiting" } });
    });
    await waitFor(() => expect(calls("a")).toBe(2));
    expect(sendButton().disabled).toBe(true);
    expect(screen.getByText("answer A")).toBeTruthy();
    await waitFor(() => expect(calls("a")).toBe(3), { timeout: 3000 });
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    expect(composer().value).toBe("waiting");
  });

  it("stops retrying once the employee has left the conversation", async () => {
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    failures.set("a", 100);
    await open("First one");
    await waitFor(() => expect(calls("a")).toBe(2));
    await open("Second one");
    const seen = calls("a");
    await new Promise((r) => setTimeout(r, 2500));
    expect(calls("a")).toBe(seen);
  });

  it("says why after 3 s of failures", async () => {
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    failures.set("a", 100);
    await open("First one");
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "x" } });
    });
    expect(sendButton()).toHaveAccessibleDescription(/Refreshing this conversation/);
    await waitFor(
      () =>
        expect(sendButton()).toHaveAccessibleDescription(
          "Can't refresh this conversation. Retrying…"
        ),
      { timeout: 5000 }
    );
    expect(sendButton().title).toBe("Can't refresh this conversation. Retrying…");
  });
});

describe("ChatScreen - edge cases", () => {
  async function withThirdConversation() {
    LIST = [...LIST, makeConversation({ id: "c", title: "Third one" })];
    SERVER.c = {
      messages: [message(1, "user", "question C"), message(2, "assistant", "answer C")],
    };
  }

  it("leaving a cache hit before its read lands, for a never-opened conversation, paints nothing of the previous one", async () => {
    await withThirdConversation();
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    expect(screen.getByText("answer A")).toBeTruthy();
    hold.add("c");
    await open("Third one");
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(screen.queryByText("answer B")).toBeNull();
    expect(screen.queryByText("answer A")).toBeNull();
  });

  it("B's running turn is not followed on C when C's read fails", async () => {
    await withThirdConversation();
    SERVER.b = {
      messages: [message(1, "user", "question B")],
      active_turn: { status: "running", turn_id: "tb", user_message_id: "m-1" },
    };
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByTestId("stop-turn")).toBeTruthy());
    hold.add("a");
    await open("First one");
    await waitFor(() => expect(screen.queryByTestId("stop-turn")).toBeNull());
    failures.set("c", 1);
    await open("Third one");
    await act(async () => {
      await new Promise((r) => setTimeout(r, 200));
    });
    expect(screen.queryByTestId("stop-turn")).toBeNull();
  });

  it("a read that can never succeed (404) is final: no retry, the entry is dropped, Send is not held", async () => {
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    failStatus.set("a", 404);
    await open("First one");
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "typed" } });
    });
    await waitFor(() => expect(peekCachedConversation("a")).toBeNull());
    // Nothing of the conversation the server refused stays on screen.
    await waitFor(() => expect(screen.queryByText("answer A")).toBeNull());
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    const seen = calls("a");
    await new Promise((r) => setTimeout(r, 1500));
    expect(calls("a")).toBe(seen);
    // A later open of another conversation is unaffected.
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
  });

  it("a failed run's Retry and Continue are held with the rest of the painted conversation", async () => {
    const runRetry = {
      automation_id: "auto-1",
      run_id: "run-1",
      can_retry: true,
      can_continue: true,
      wrote: false,
      wrote_tools: [],
    };
    SERVER.a.messages = [
      message(1, "assistant", "the run failed", {
        automation_run_id: "run-1",
        run_retry: runRetry,
      }),
    ];
    await boot("the run failed");
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    const continueBtn = () => screen.getByRole("button", { name: "Continue" }) as HTMLButtonElement;
    expect(continueBtn().disabled).toBe(true);
    await releaseAll();
    await waitFor(() => expect(continueBtn().disabled).toBe(false));
  });

  it("a late reply for a conversation left behind changes nothing on the one now open", async () => {
    await boot();
    await open("Second one");
    await waitFor(() => expect(screen.getByText("answer B")).toBeTruthy());
    hold.add("a");
    await open("First one");
    hold.delete("a");
    await open("Second one");
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "typed on B" } });
    });
    await waitFor(() => expect(sendButton().disabled).toBe(false));
    await releaseAll();
    expect(screen.queryByText("answer A")).toBeNull();
    expect(screen.getByText("answer B")).toBeTruthy();
    expect(sendButton().disabled).toBe(false);
  });

  it("New chat keeps the live turns of the conversation it leaves for the way back", async () => {
    const ws = await boot();
    await act(async () => {
      fireEvent.change(composer(), { target: { value: "live question" } });
    });
    await act(async () => sendButton().click());
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "live answer" });
    });
    await waitFor(() => expect(screen.getByText("live answer")).toBeTruthy());
    await userEvent.click(screen.getByRole("button", { name: "+ New", exact: true }));
    await waitFor(() => expect(screen.queryByText("live answer")).toBeNull());
    hold.add("a");
    await open("First one");
    expect(screen.getByText("live answer")).toBeTruthy();
    expect(screen.getByText("answer A")).toBeTruthy();
  });
});
