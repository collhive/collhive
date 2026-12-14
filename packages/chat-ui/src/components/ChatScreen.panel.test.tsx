/**
 * Sociable ChatScreen tests for the screens that open in the main panel
 *Teach a skill and Automations keep the sidebar and the top
 * bar, the conversation stays mounted underneath (draft, a streaming turn),
 * and leaving a screen with unsaved edits asks "Discard changes?" first.
 * Only the WebSocket and fetch seams are faked.
 */
import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import type { ConversationSummary } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
}

const LIST: ConversationSummary[] = [
  makeConversation({ id: "a", title: "First one" }),
  makeConversation({ id: "b", title: "Second one" }),
];

/** A few turns for every conversation, so the thread has content whose height the scroll tests can follow. */
function scrollMessages(id: string) {
  const out = [];
  for (let i = 0; i < 3; i++) {
    for (const role of ["user", "assistant"] as const) {
      const sequence = i * 2 + (role === "user" ? 1 : 2);
      out.push({
        id: `${id}-m-${sequence}`,
        sequence,
        role,
        content: `${id} ${role} ${i}`,
        created_at: "2026-10-06T10:00:00Z",
        trace_events: [],
        is_error: false,
        is_clarification: false,
        images: [],
        automation_run_id: null,
        retry: null,
      });
    }
  }
  return out;
}

// A held "create skill" request: the test finishes it when it wants the save to land.
let finishCreate: (() => void) | null = null;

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
    if (url.includes("/api/skills/teachable-tools")) return json([]);
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && detail[1] !== "groups") {
      const row = LIST.find((c) => c.id === detail[1]);
      return json({
        ...row,
        is_monitoring: false,
        messages: scrollMessages(detail[1]),
        active_turn: null,
        personas: [{ id: "p1", name: "Sales Ops", icon_url: null, available: true }],
      });
    }
    if (url.includes("/api/conversations/groups"))
      return json([makeGroup({ conversations: LIST })]);
    if (url.includes("/api/conversations")) return json(LIST);
    if (url.endsWith("/api/skills") && init?.method === "POST") {
      return new Promise<Response>((resolve) => {
        finishCreate = () =>
          resolve(new Response(JSON.stringify({ id: "s1", display_name: "x" }), { status: 201 }));
      });
    }
    if (url.includes("/api/skills")) return json([]);
    if (url.includes("/api/personas")) {
      return json([
        { id: "p1", name: "Sales Ops", description: null, icon_url: null, skill_count: 0 },
        ...(secondPersona
          ? [{ id: "p2", name: "Support", description: null, icon_url: null, skill_count: 0 }]
          : []),
      ]);
    }
    if (url.includes("/api/automations")) return json([]);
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

// A second connected persona, for the test that needs a choice of persona.
let secondPersona = false;
let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  secondPersona = false;
  finishCreate = null;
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

async function boot(onSignOut: () => void | Promise<void> = vi.fn()): Promise<FakeWebSocket> {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={onSignOut} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  // The last-conversation rule opens the most recent one; wait for its title in the list.
  await waitFor(() => expect(screen.getByText("First one")).toBeTruthy());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

function composer(): HTMLTextAreaElement {
  return document.querySelector("textarea") as HTMLTextAreaElement;
}

async function openTeach() {
  const row = await screen.findByRole("button", { name: /^Teach .+ a skill$/ });
  fireEvent.click(row);
  await screen.findByText("Teach Sales Ops a skill");
}

const panelScreen = () => screen.queryByTestId("chat-panel-screen");

describe("ChatScreen — screens open in the main panel", () => {
  it("Teach a skill opens with the sidebar and the top bar still there; the thread is hidden, not gone", async () => {
    await boot();
    await openTeach();

    expect(panelScreen()).not.toBeNull();
    // Sidebar: its conversations and Workforce card are still rendered.
    expect(screen.getByText("First one")).toBeTruthy();
    expect(screen.getByText("Personas")).toBeTruthy();
    // Top bar: the app name and the user badge are still rendered.
    expect(screen.getByText("CollHive")).toBeTruthy();
    expect(screen.getByRole("button", { name: /test/i })).toBeTruthy();
    // The conversation is kept, only hidden.
    const chat = screen.getByTestId("chat-panel");
    expect(chat.getAttribute("aria-hidden")).toBe("true");
    expect(chat.style.visibility).toBe("hidden");
    expect(screen.getByTestId("message-thread")).toBeTruthy();
  });

  it("Back to chat returns to the same conversation with its composer draft intact", async () => {
    await boot();
    fireEvent.click(screen.getByText("Second one"));
    await waitFor(() => expect(composer().disabled).toBe(false));
    fireEvent.change(composer(), { target: { value: "half a thought" } });

    await openTeach();
    fireEvent.click(screen.getByText("Back to chat"));

    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(screen.getByTestId("chat-panel").getAttribute("aria-hidden")).toBeNull();
    expect(composer().value).toBe("half a thought");
  });

  it("a turn in flight keeps streaming while a screen is open and has landed on return", async () => {
    const ws = await boot();
    await waitFor(() => expect(composer().disabled).toBe(false));
    fireEvent.change(composer(), { target: { value: "first question" } });
    await act(async () => {
      screen.getByRole("button", { name: "Send" }).click();
    });
    await waitFor(() => expect(ws.sent.some((f) => "message" in f)).toBe(true));

    await openTeach();
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "answer while away" });
    });
    fireEvent.click(screen.getByText("Back to chat"));

    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(await screen.findByText("answer while away")).toBeTruthy();
  });

  it("clicking a conversation with nothing unsaved switches at once, no confirm", async () => {
    await boot();
    await openTeach();
    fireEvent.click(screen.getByText("Second one"));

    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("an unsaved Teach form asks first: Keep editing stays, Discard goes to the conversation", async () => {
    await boot();
    await openTeach();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Half typed" } });

    fireEvent.click(screen.getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByText("Discard changes?")).toBeNull());
    expect(panelScreen()).not.toBeNull();
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Half typed");

    fireEvent.click(screen.getByText("Second one"));
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("the Recent conversations + and the Automations + go through the guard too", async () => {
    await boot();
    await openTeach();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Half typed" } });

    for (const name of [/^New chat with /, /^New automation on /]) {
      fireEvent.click(screen.getByRole("button", { name }));
      expect(await screen.findByText("Discard changes?")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
      await waitFor(() => expect(screen.queryByText("Discard changes?")).toBeNull());
      expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Half typed");
    }

    // Discard on the new-chat +: the screen closes and a new chat starts with that persona.
    fireEvent.click(screen.getByRole("button", { name: /^New chat with / }));
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(composer().value).toBe("");
  });

  it("the Recent conversations + starts a new chat with THAT persona alone (two personas, so nothing is preselected for it)", async () => {
    secondPersona = true;
    const ws = await boot();
    fireEvent.click(await screen.findByRole("button", { name: "Expand persona Support" }));
    fireEvent.click(await screen.findByRole("button", { name: "New chat with Support" }));
    await waitFor(() => expect(composer().disabled).toBe(false));
    fireEvent.change(composer(), { target: { value: "hello" } });
    await act(async () => {
      screen.getByRole("button", { name: "Send" }).click();
    });
    await waitFor(() => expect(ws.sent.some((f) => "message" in f)).toBe(true));
    const frame = ws.sent.find((f) => "message" in f) as unknown as Record<string, unknown>;
    expect(frame.persona_ids).toEqual(["p2"]);
  });

  it("the guard covers New chat, another Teach and the settings menu, not only conversations", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await openTeach();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Half typed" } });

    // New chat (the sidebar's "+ New"): asks, Keep editing stays.
    fireEvent.click(screen.getByRole("button", { name: "+ New" }));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Half typed");

    // Another "+ Teach a skill": asks too, and nothing moved.
    fireEvent.click(screen.getByRole("button", { name: /^Teach .+ a skill$/ }));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Half typed");

    // The settings menu: asks; Discard opens the Automations screen in the same panel.
    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    expect(screen.getByText("Teach Sales Ops a skill")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByText("Teach Sales Ops a skill")).toBeNull());
    expect(
      await within(screen.getByTestId("chat-panel-screen")).findByText("Automations")
    ).toBeTruthy();
  });

  it("a Teach form that finishes saving while the confirm is up closes the screen and drops the confirm", async () => {
    await boot();
    await openTeach();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Half typed" } });
    fireEvent.click(screen.getByText("Create skill"));
    await waitFor(() => expect(finishCreate).not.toBeNull());

    fireEvent.click(screen.getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
    await act(async () => {
      finishCreate?.();
    });

    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(screen.queryByText("Discard changes?")).toBeNull();
  });

  it("Escape closes a clean screen", async () => {
    await boot();
    // Automations from the menu has nothing unsaved: Escape leaves it.
    const user = userEvent.setup({ delay: null });
    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
    await screen.findByTestId("chat-panel-screen");
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(panelScreen()).toBeNull());
  });

  it("a turn that ends in the conversation under an open screen is not marked seen until the employee is back", async () => {
    const ws = await boot();
    const seenIds = () =>
      ws.sent.filter((f) => f.type === "conversation_seen").map((f) => f.conversation_id);
    await waitFor(() => expect(seenIds()).toEqual(["a"]));

    await openTeach();
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "a", activity: "ready" });
    });
    // Nobody is looking at it: no seen frame went to the server.
    expect(seenIds()).toEqual(["a"]);

    fireEvent.click(screen.getByText("Back to chat"));
    await waitFor(() => expect(seenIds()).toEqual(["a", "a"]));
  });

  it("Escape on the settings menu closes only the menu, not the screen beneath it", async () => {
    const user = userEvent.setup({ delay: null });
    await boot();
    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Automations" }));
    await screen.findByTestId("chat-panel-screen");

    await user.click(screen.getByRole("button", { name: /test/i }));
    await screen.findByRole("menuitem", { name: "Sign out" });
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

    await waitFor(() => expect(screen.queryByRole("menuitem", { name: "Sign out" })).toBeNull());
    expect(panelScreen()).not.toBeNull();
  });

  it("a Sign out that fails after Discard leaves the screen dirty: the next way out asks again", async () => {
    const user = userEvent.setup({ delay: null });
    const onSignOut = vi.fn().mockRejectedValue(new Error("sign-out failed"));
    await boot(onSignOut);
    await openTeach();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Half typed" } });

    await user.click(screen.getByRole("button", { name: /test/i }));
    await user.click(await screen.findByRole("menuitem", { name: "Sign out" }));
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(onSignOut).toHaveBeenCalled());
    // Still on the form, with its text.
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Half typed");

    fireEvent.click(screen.getByText("Second one"));
    expect(await screen.findByText("Discard changes?")).toBeTruthy();
  });

  it("selecting a conversation whose turn ended under the screen marks it seen once, not twice", async () => {
    const ws = await boot();
    const seenIds = () =>
      ws.sent.filter((f) => f.type === "conversation_seen").map((f) => f.conversation_id);
    await waitFor(() => expect(seenIds()).toEqual(["a"]));

    await openTeach();
    await act(async () => {
      ws.triggerFrame({ type: "conversation_activity", conversation_id: "b", activity: "ready" });
    });
    expect(seenIds()).toEqual(["a"]);

    fireEvent.click(screen.getByText("Second one"));
    await waitFor(() => expect(seenIds()).toEqual(["a", "b"]));
    await act(async () => {});
    expect(seenIds()).toEqual(["a", "b"]);
  });
});

describe("ChatScreen — the thread's scroll position", () => {
  const tops = new WeakMap<Element, number>();
  const isThread = (el: Element) => el.getAttribute("data-testid") === "message-thread";
  const proto = window.HTMLElement.prototype as unknown as Record<string, unknown>;
  const saved: Record<string, PropertyDescriptor | undefined> = {};
  const VIEW = 500;
  const BUBBLE = 1000;
  const endOf = (el: Element) => el.scrollHeight - VIEW;

  beforeEach(() => {
    for (const key of ["scrollHeight", "clientHeight", "scrollTop"]) {
      saved[key] = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, key);
    }
    Object.defineProperty(proto, "scrollHeight", {
      configurable: true,
      get() {
        // The thread's height follows what is rendered in it, like a real layout.
        if (!isThread(this as Element)) return 0;
        const bubbles = (this as Element).querySelectorAll('[data-testid="assistant-bubble"]');
        return VIEW + bubbles.length * BUBBLE;
      },
    });
    Object.defineProperty(proto, "clientHeight", {
      configurable: true,
      get() {
        return isThread(this as Element) ? VIEW : 0;
      },
    });
    Object.defineProperty(proto, "scrollTop", {
      configurable: true,
      get() {
        return tops.get(this as Element) ?? 0;
      },
      set(v: number) {
        tops.set(this as Element, Math.max(0, Math.min(v, endOf(this as Element))));
      },
    });
  });

  afterEach(() => {
    for (const key of ["scrollHeight", "clientHeight", "scrollTop"]) {
      const d = saved[key];
      if (d) Object.defineProperty(proto, key, d);
      else delete proto[key];
    }
  });

  it("opening a conversation lands at its end, and Back to chat keeps a scrolled-up position", async () => {
    await boot();
    const thread = screen.getByTestId("message-thread");
    // The open conversation is at its end from the first paint.
    await waitFor(() => expect(thread.scrollHeight).toBeGreaterThan(VIEW));
    expect(thread.scrollTop).toBe(endOf(thread));

    // The reader scrolls up, opens a screen, and comes back.
    fireEvent.wheel(thread, { deltaY: -100 });
    thread.scrollTop = 1200;
    fireEvent.scroll(thread);
    await openTeach();
    thread.scrollTop = 0; // whatever the hidden layout did meanwhile
    fireEvent.click(screen.getByText("Back to chat"));
    await waitFor(() => expect(panelScreen()).toBeNull());
    expect(screen.getByTestId("message-thread").scrollTop).toBe(1200);

    // A different conversation opens at its end.
    fireEvent.click(screen.getByText("Second one"));
    await waitFor(() => {
      const el = screen.getByTestId("message-thread");
      expect(el.scrollHeight).toBeGreaterThan(VIEW);
      expect(el.scrollTop).toBe(endOf(el));
    });
  });
});
