/**
 * The server-saved draft in the web/desktop ChatScreen - the
 * "Save as draft" button and Ctrl/Cmd+S, the dashed pill (click loads, x
 * discards), the "Draft saved" announcement, a send clearing the draft, and the
 * the cached paint never bringing a discarded or sent draft back. Drives the
 * real ChatScreen -> useChatEngine stack; only the WebSocket and fetch seams are
 * faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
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
type Draft = { text: string; updated_at: string };
let DRAFTS: Record<string, Draft> = {};
let draftCalls: { method: string; id: string; body: unknown }[] = [];
// While set, a conversation read never answers (the cached paint stays up).
let holdDetail = false;
let putFails = false;
// When set, a draft request of this method waits for the gate to open.
let gate: { method: string; open: Promise<void> } | null = null;
let goneIds = new Set<string>();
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
    const draftRoute = url.match(/\/api\/conversations\/([^/?]+)\/draft$/);
    if (draftRoute) {
      const id = draftRoute[1];
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      draftCalls.push({ method, id, body });
      if (gate && gate.method === method) {
        const g = gate;
        gate = null;
        return g.open.then(() => makeFakeFetch()(url, init));
      }
      if (method === "PUT") {
        if (putFails) return Promise.resolve(new Response("{}", { status: 500 }));
        DRAFTS[id] = { text: body.text, updated_at: "2026-10-28T10:00:00Z" };
        return json(DRAFTS[id]);
      }
      delete DRAFTS[id];
      return Promise.resolve(new Response(null, { status: 204 }));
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
      if (goneIds.has(detail[1])) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "gone" }), { status: 404 }));
      }
      if (holdDetail) return new Promise(() => {});
      return json({
        draft: DRAFTS[detail[1]] ?? null,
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
  DRAFTS = {};
  draftCalls = [];
  holdDetail = false;
  putFails = false;
  gate = null;
  goneIds = new Set();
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

const pill = () => screen.queryByTestId("draft-pill");
const saveButton = () => screen.queryByRole("button", { name: "Save as draft" });

describe("ChatScreen - the server-saved draft (part 2)", () => {
  it("shows a conversation's saved draft as a dashed pill with its first words", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "x".repeat(60), updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(pill()?.textContent).toBe(`Draft: ${"x".repeat(40)}…`);
    expect((pill()?.firstElementChild as HTMLElement).style.border).toContain("dashed");
    await openByTitle("Second one");
    await waitFor(() => expect(pill()).toBeNull());
  });

  it("shows no pill and no save button in New chat", async () => {
    LIST = [];
    await boot("CollHive");
    type("typed in new chat");
    expect(pill()).toBeNull();
    expect(saveButton()).toBeNull();
  });

  it("shows the save button only in a conversation with text typed", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    expect(saveButton()).toBeNull();
    type("   ");
    expect(saveButton()).toBeNull();
    type("hello");
    expect(saveButton()).not.toBeNull();
  });

  it("saves from the button: PUT, pill, 'Draft saved' announcement, composer cleared", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    type("remember this");
    await userEvent.click(saveButton() as HTMLElement);
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(draftCalls).toEqual([{ method: "PUT", id: "a", body: { text: "remember this" } }]);
    expect(pill()?.textContent).toBe("Draft: remember this");
    expect(composer().value).toBe("");
    expect(saveButton()).toBeNull();
    expect(
      screen
        .getAllByRole("status")
        .some((el) => el.textContent === "Draft saved. Select the draft to continue editing.")
    ).toBe(true);
  });

  it.each([
    ["ctrlKey", { ctrlKey: true }],
    ["metaKey", { metaKey: true }],
  ])("saves on %s+S in the composer and stops the browser's save dialog", async (_n, mods) => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    type("by shortcut");
    const notPrevented = fireEvent.keyDown(composer(), { key: "s", ...mods });
    expect(notPrevented).toBe(false);
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(draftCalls[0]).toEqual({ method: "PUT", id: "a", body: { text: "by shortcut" } });
  });

  it("Ctrl+S with nothing to save sends nothing", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    fireEvent.keyDown(composer(), { key: "s", ctrlKey: true });
    expect(draftCalls).toEqual([]);
  });

  it("clicking the pill replaces the composer text with the draft, which stays saved", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "the saved words", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    type("typed meanwhile");
    await userEvent.click(screen.getByTestId("draft-pill-load"));
    expect(composer().value).toBe("the saved words");
    expect(pill()).not.toBeNull();
    expect(draftCalls).toEqual([]);
  });

  it("the pill's x ('Discard draft') deletes the draft and removes the pill", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(pill()).toBeNull());
    expect(draftCalls).toEqual([{ method: "DELETE", id: "a", body: null }]);
    expect(screen.getByTestId("draft-discarded").textContent).toContain("Draft discarded");
  });

  it("Undo on the discarded notice saves the text back and the pill returns", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(screen.queryByTestId("draft-discarded")).not.toBeNull());
    expect(
      screen.getAllByRole("status").some((el) => /Draft discarded/.test(el.textContent ?? ""))
    ).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(pill()?.textContent).toBe("Draft: to discard");
    expect(screen.queryByTestId("draft-discarded")).toBeNull();
    expect(draftCalls.map((c) => c.method)).toEqual(["DELETE", "PUT"]);
    expect(draftCalls[1]).toEqual({ method: "PUT", id: "a", body: { text: "to discard" } });
  });

  it("moves focus to Undo after the x, to the pill after Undo, and to the composer after a failed Undo", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-undo")));
    expect(screen.getByRole("button", { name: "Undo discard draft" }).textContent).toBe("Undo");
    await userEvent.click(screen.getByTestId("draft-undo"));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-pill-load")));
    // Again, with the Undo's save failing: the text returns to the composer, focus follows.
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-undo")));
    putFails = true;
    await userEvent.click(screen.getByTestId("draft-undo"));
    await waitFor(() => expect(composer().value).toBe("to discard"));
    expect(document.activeElement).toBe(composer());
  });

  it("the notice expires after 8 s even though Undo has the focus the notice gave it", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
      await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-undo")));
      await act(async () => {
        vi.advanceTimersByTime(7000);
      });
      expect(screen.queryByTestId("draft-discarded")).not.toBeNull();
      await act(async () => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.queryByTestId("draft-discarded")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("holds the timer while the pointer is over Undo, and restarts the full time after", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
      await waitFor(() => expect(screen.queryByTestId("draft-undo")).not.toBeNull());
      fireEvent.mouseEnter(screen.getByTestId("draft-undo"));
      await act(async () => {
        vi.advanceTimersByTime(30000);
      });
      expect(screen.queryByTestId("draft-discarded")).not.toBeNull();
      fireEvent.mouseLeave(screen.getByTestId("draft-undo"));
      await act(async () => {
        vi.advanceTimersByTime(7000);
      });
      expect(screen.queryByTestId("draft-discarded")).not.toBeNull();
      await act(async () => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.queryByTestId("draft-discarded")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("holds the timer once the employee moves focus onto Undo themselves", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
      await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-undo")));
      // Away and back (Tab, Shift+Tab): a user-driven focus holds.
      await act(async () => {
        (document.activeElement as HTMLElement).blur();
        screen.getByTestId("draft-undo").focus();
      });
      await act(async () => {
        vi.advanceTimersByTime(30000);
      });
      expect(screen.queryByTestId("draft-discarded")).not.toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not move focus to Undo while the employee is typing in the composer", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    let openGate: () => void = () => {};
    gate = { method: "DELETE", open: new Promise<void>((r) => (openGate = r)) };
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    // The employee clicks into the composer and types before the DELETE answers.
    composer().focus();
    type("typing on");
    await act(async () => openGate());
    await waitFor(() => expect(screen.queryByTestId("draft-undo")).not.toBeNull());
    expect(document.activeElement).toBe(composer());
    expect(composer().value).toBe("typing on");
  });

  it("does not move focus to the pill when the employee is in the composer as Undo answers", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(screen.queryByTestId("draft-undo")).not.toBeNull());
    let openGate: () => void = () => {};
    gate = { method: "PUT", open: new Promise<void>((r) => (openGate = r)) };
    await userEvent.click(screen.getByTestId("draft-undo"));
    // The employee clicks into the composer and types while the PUT is in flight.
    composer().focus();
    type("typing on");
    await act(async () => openGate());
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(document.activeElement).toBe(composer());
    expect(composer().value).toBe("typing on");
  });

  it("a focus request is single-use: a later pill mount does not take focus", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(screen.queryByTestId("draft-undo")).not.toBeNull());
    await userEvent.click(screen.getByTestId("draft-undo"));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-pill-load")));
    // Focus ends up on the page body, and the pill is mounted afresh (a save from the shortcut).
    await act(async () => {
      (document.activeElement as HTMLElement).blur();
    });
    type("a new thought");
    fireEvent.keyDown(composer(), { key: "s", ctrlKey: true });
    await waitFor(() => expect(pill()?.textContent).toBe("Draft: a new thought"));
    await act(async () => {
      (document.activeElement as HTMLElement | null)?.blur();
    });
    await openByTitle("Second one");
    holdDetail = true;
    await act(async () => {
      (document.activeElement as HTMLElement | null)?.blur();
    });
    // A click that leaves focus on the body, so the only thing that could move it is a stale request.
    fireEvent.click(screen.getByText("First one"));
    await waitFor(() => expect(pill()).not.toBeNull());
    expect(document.activeElement).toBe(document.body);
  });

  it("a failed Undo does not take focus from another control the employee moved to", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(screen.queryByTestId("draft-undo")).not.toBeNull());
    let openGate: () => void = () => {};
    gate = { method: "PUT", open: new Promise<void>((r) => (openGate = r)) };
    putFails = true;
    await userEvent.click(screen.getByTestId("draft-undo"));
    // While the PUT is in flight the employee moves to another control.
    const other = screen.getByText("Second one").closest("button") as HTMLElement;
    other.focus();
    expect(document.activeElement).toBe(other);
    await act(async () => openGate());
    await waitFor(() => expect(composer().value).toBe("to discard"));
    expect(document.activeElement).toBe(other);
  });

  it("blurring the automatic focus on Undo does not restart the 8 s", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      // × with the keyboard: Undo takes the focus on its own.
      screen.getByRole("button", { name: "Discard draft" }).focus();
      await userEvent.keyboard("{Enter}");
      await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId("draft-undo")));
      await act(async () => {
        vi.advanceTimersByTime(5000);
      });
      // A click into the composer at 5 s takes the focus off Undo: no hold ever began.
      await act(async () => {
        composer().focus();
      });
      await act(async () => {
        vi.advanceTimersByTime(3100);
      });
      expect(screen.queryByTestId("draft-discarded")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("the discarded notice is gone after a conversation switch", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(screen.queryByTestId("draft-discarded")).not.toBeNull());
    await openByTitle("Second one");
    await openByTitle("First one");
    expect(screen.queryByTestId("draft-discarded")).toBeNull();
  });

  it("a discarded draft does not come back from the cached paint on a switch back", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "to discard", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Discard draft" }));
    await waitFor(() => expect(pill()).toBeNull());
    await openByTitle("Second one");
    holdDetail = true; // the re-read of "a" never answers: only the cached paint shows
    await openByTitle("First one");
    await act(async () => {});
    expect(pill()).toBeNull();
  });

  it("a saved draft does show from the cached paint on a switch back", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    type("kept");
    await userEvent.click(saveButton() as HTMLElement);
    await waitFor(() => expect(pill()).not.toBeNull());
    await openByTitle("Second one");
    await waitFor(() => expect(pill()).toBeNull());
    holdDetail = true;
    await openByTitle("First one");
    await act(async () => {});
    expect(pill()?.textContent).toBe("Draft: kept");
  });

  it("a send clears the pill, and the cached paint does not bring it back", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "about to send", updated_at: "2026-10-27T10:00:00Z" };
    const ws = await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await userEvent.click(screen.getByTestId("draft-pill-load"));
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(ws.sent.some((f) => f.type === "message" || f.message === "about to send")).toBe(true);
    await waitFor(() => expect(pill()).toBeNull());
    // The server deletes it with the prompt (the fake does not), so a stale
    // fresh read must not be what the check rests on: the cached paint is.
    delete DRAFTS.a;
    await openByTitle("Second one");
    holdDetail = true;
    await openByTitle("First one");
    await act(async () => {});
    expect(pill()).toBeNull();
  });

  it("a conversation that is gone on its re-read no longer offers its draft", async () => {
    LIST = TWO();
    DRAFTS.a = { text: "left behind", updated_at: "2026-10-27T10:00:00Z" };
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(pill()).not.toBeNull());
    await openByTitle("Second one");
    await waitFor(() => expect(pill()).toBeNull());
    goneIds.add("a"); // deleted elsewhere: the re-read answers 404
    await openByTitle("First one");
    await waitFor(() => expect(pill()).toBeNull());
    expect(screen.queryByRole("button", { name: "Discard draft" })).toBeNull();
  });

  it("Ctrl/Cmd+S with nothing to save still stops the browser's save dialog", async () => {
    LIST = TWO();
    await boot("Second one");
    await openByTitle("First one");
    await waitFor(() => expect(composer().disabled).toBe(false));
    expect(fireEvent.keyDown(composer(), { key: "s", ctrlKey: true })).toBe(false);
    expect(fireEvent.keyDown(composer(), { key: "s", metaKey: true })).toBe(false);
    expect(draftCalls).toEqual([]);
  });
});
