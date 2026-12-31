/**
 * Sociable, ChatScreen-level regression test: the
 * persona selection must not go blank the instant a conversation is
 * created (checked through the `/` skill picker, which reads the selection
 * from the `conversation_created` frame; the Workforce card stays open too).
 *
 * Root cause (see ChatScreen.tsx / useChatEngine.ts for the fix): while a
 * just-created conversation's first turn is still in flight,
 * `effectiveDetailId` is deliberately forced to `null` (so the detail fetch
 * can't clobber the live turn) — which meant `useConversation` never fetched
 * `ConversationDetail.personas` for that conversation AT ALL, so every reader
 * of the open conversation's selection (the `/` skill picker, the composer's
 * persona block and the Workforce sidebar's expand target), which switch their
 * source to `detail?.personas` the instant `selectedId !== null`, had no
 * selection to read. The fix carries the just-committed selection on the
 * `conversation_created` frame itself (server-authoritative) so those readers
 * have it in that window without needing the detail fetch. This file guards it
 * through the `/` picker; the expand target is guarded by
 * `ChatScreen.teachSkill.test.tsx`.
 *
 * Also covers access = persona connections, no
 * "automatic" mode): the picker has no Automatic entry; a caller with
 * exactly one persona gets it pre-selected; zero personas renders the
 * not-connected empty state with sending disabled; with several personas
 * sending stays disabled until at least one is picked.
 *
 * Drives the REAL ChatScreen -> useChatSession -> useChatEngine ->
 * usePersonas/useConversations/useConversation stack; only the global
 * WebSocket and fetch are faked (same harness shape as
 * ChatScreen.branchRun.test.tsx / useChatEngine.personaSelection.test.tsx).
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
      const frame = JSON.parse(data);
      // The bearer token's first frame is the transport's, not a chat frame.
      if (frame.type !== "auth" && frame.type !== "presence") this.sentFrames.push(frame);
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
const FINANCE_ID = "persona-finance";
const CONV_ID = "conv-new-1";

const SALES_OPS = {
  id: PERSONA_ID,
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 2,
};
const FINANCE = {
  id: FINANCE_ID,
  name: "Finance",
  description: null,
  icon_url: null,
  skill_count: 1,
};

// One skill Sales Ops offers: the `/` picker lists it only while the open
// conversation's persona selection (`pickerSelectionIds`) contains Sales Ops.
const SALES_SKILL = {
  id: "skill-sales-1",
  name: "book-a-meeting",
  display_name: "Book a meeting",
  description: null,
  persona_ids: [PERSONA_ID],
  expects: null,
};

/** Type `/` and assert the selection's skill is listed, then close and clear. */
async function expectSalesSkillInSlashPicker() {
  const textarea = screen.getByPlaceholderText("Message…") as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "/" } });
  const picker = await screen.findByTestId("skill-picker");
  expect(picker).toHaveTextContent("Book a meeting");
  fireEvent.keyDown(textarea, { key: "Escape" });
  fireEvent.change(textarea, { target: { value: "" } });
  await waitFor(() => expect(screen.queryByTestId("skill-picker")).toBeNull());
}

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
      return Promise.resolve(new Response(JSON.stringify([SALES_SKILL]), { status: 200 }));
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
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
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
  // A run leaves its remembered conversation; the next starts clean.
  localStorage.clear();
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

// ---------------------------------------------------------------------------
// Test
// ---------------------------------------------------------------------------

describe("ChatScreen — persona selection survives conversation creation", () => {
  it("keeps the selected persona (its `/` skills, its open card) after conversation_created + the response arrives", async () => {
    renderChatScreen();

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;

    // The "Start a conversation" picker renders with the one accessible persona.
    //  The Workforce sidebar ALSO renders a "Sales Ops"
    // button (its collapsed persona row), so a bare name match is
    // ambiguous — scope to the one NOT inside the sidebar <aside>.
    const personaCard = (await screen.findAllByRole("button", { name: /Sales Ops/ })).find(
      (el) => !el.closest("aside")
    ) as HTMLElement;
    expect(personaCard).toBeDefined();

    // Before the first send: the open Workforce card follows the picker's own live selection
    // — the caller's only persona, pre-selected, no click.
    await waitFor(() => expect(personaCard).toHaveAttribute("aria-pressed", "true"));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Collapse persona Sales Ops", expanded: true })
      ).toBeInTheDocument()
    );

    // Send the first message.
    const textarea = screen.getByPlaceholderText("Message…");
    await act(async () => {
      await (async () => {
        (textarea as HTMLTextAreaElement).focus();
      })();
    });
    await act(async () => {
      (textarea as HTMLTextAreaElement).dispatchEvent(new Event("focus"));
    });
    // Fire a change via the React-controlled textarea.
    const nativeSetter = Object.getOwnPropertyDescriptor(
      window.HTMLTextAreaElement.prototype,
      "value"
    )?.set;
    await act(async () => {
      nativeSetter?.call(textarea, "hello there");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const sendButton = screen.getByLabelText("Send");
    await act(async () => {
      sendButton.click();
    });

    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toEqual([PERSONA_ID]);
    expect(ws.sentFrames[0].conversation_id).toBeUndefined();

    // Server creates the conversation, carrying the just-committed selection
    // on the frame itself (the actual fix under test).
    await act(async () => {
      ws.triggerFrame({
        type: "conversation_created",
        conversation_id: CONV_ID,
        personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
      });
    });

    // THE regression: selectedId is now non-null so every reader switches its
    // source to `detail?.personas`, but `effectiveDetailId` stays forced to
    // null (conversationCreatedRef is still set) so `detail` never populates
    // for this conversation. The `/` picker (`pickerSelectionIds`) reads the
    // frame's selection in this window — it goes empty if that branch breaks.
    // The open card alone cannot prove it: the open set only ever grows.
    await expectSalesSkillInSlashPicker();
    expect(
      screen.getByRole("button", { name: "Collapse persona Sales Ops", expanded: true })
    ).toBeInTheDocument();

    // ...and it must survive past the turn actually completing, too.
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Hi! How can I help?" });
    });
    await waitFor(() => expect(screen.getByText("Hi! How can I help?")).toBeInTheDocument());
    await expectSalesSkillInSlashPicker();
    expect(
      screen.getByRole("button", { name: "Collapse persona Sales Ops", expanded: true })
    ).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Connections only, no "automatic" mode
// ---------------------------------------------------------------------------

async function bootScreen(personas: unknown[]) {
  renderChatScreen(personas);
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByTestId("persona-selector")).toBeInTheDocument());
  return FakeWebSocket.lastInstance as FakeWebSocket;
}

function pickerCard(name: string): HTMLElement {
  const card = screen
    .getAllByRole("button", { name: new RegExp(name) })
    .find((el) => !el.closest("aside"));
  if (!card) throw new Error(`no picker card for ${name}`);
  return card;
}

function typeMessage(text: string) {
  const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: text } });
  return textarea;
}

describe("ChatScreen — persona picker and send gating", () => {
  it("the picker has no Automatic entry — only the caller's personas", async () => {
    await bootScreen([SALES_OPS, FINANCE]);
    await waitFor(() => expect(pickerCard("Finance")).toBeInTheDocument());

    const picker = screen.getByTestId("persona-selector");
    expect(picker).not.toHaveTextContent("Automatic");
    expect(picker.querySelectorAll("button")).toHaveLength(2);
  });

  it("pre-selects the caller's only persona and lets the first message go out with it", async () => {
    const ws = await bootScreen([SALES_OPS]);

    await waitFor(() => expect(pickerCard("Sales Ops")).toHaveAttribute("aria-pressed", "true"));
    typeMessage("hello");
    const send = screen.getByLabelText("Send");
    await waitFor(() => expect(send).toBeEnabled());

    await act(async () => {
      send.click();
    });
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toEqual([PERSONA_ID]);
  });

  it("with several personas, nothing is pre-selected and sending stays disabled until one is picked", async () => {
    const ws = await bootScreen([SALES_OPS, FINANCE]);
    await waitFor(() => expect(pickerCard("Finance")).toBeInTheDocument());

    expect(pickerCard("Sales Ops")).toHaveAttribute("aria-pressed", "false");
    expect(pickerCard("Finance")).toHaveAttribute("aria-pressed", "false");

    const textarea = typeMessage("hello");
    const send = screen.getByLabelText("Send");
    expect(send).toBeDisabled();
    expect(textarea).toHaveAttribute("placeholder", "Choose who to talk to above…");

    // Enter must not send either.
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(ws.sentFrames).toHaveLength(0);

    await act(async () => {
      pickerCard("Finance").click();
    });
    await waitFor(() => expect(send).toBeEnabled());
    await act(async () => {
      send.click();
    });
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));
    expect(ws.sentFrames[0].persona_ids).toEqual([FINANCE_ID]);
  });

  it("with zero personas, shows the not-connected empty state and sending is disabled", async () => {
    const ws = await bootScreen([]);

    expect(
      screen.getByText(
        "You're not connected to any persona yet. Ask your administrator to connect you."
      )
    ).toBeInTheDocument();
    expect(screen.getByTestId("persona-selector").querySelectorAll("button")).toHaveLength(0);

    const textarea = typeMessage("hello");
    expect(screen.getByLabelText("Send")).toBeDisabled();
    await waitFor(() =>
      expect(textarea).toHaveAttribute("placeholder", "No persona to talk to yet")
    );
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(ws.sentFrames).toHaveLength(0);
  });
});

describe("ChatScreen — routed + consult frames drive the pill and divider", () => {
  it("the routed frame's persona_name/persona_icon_url drive the pill; the consult frame's target_persona_name drives the divider", async () => {
    const ws = await bootScreen([SALES_OPS]);
    await waitFor(() => expect(pickerCard("Sales Ops")).toHaveAttribute("aria-pressed", "true"));

    typeMessage("where are we on Meridian?");
    const send = screen.getByLabelText("Send");
    await waitFor(() => expect(send).toBeEnabled());
    await act(async () => {
      send.click();
    });
    await waitFor(() => expect(ws.sentFrames).toHaveLength(1));

    // The pill must come straight from the frame.
    await act(async () => {
      ws.triggerFrame({
        type: "routed",
        persona_id: PERSONA_ID,
        persona_name: "Sales Ops Desk",
        persona_icon_url: "https://cdn.example.com/sales.png",
      });
    });
    const pill = await screen.findByTestId("persona-indicator");
    expect(pill).toHaveTextContent("Sales Ops Desk");
    expect(pill.querySelector("img")).toHaveAttribute("src", "https://cdn.example.com/sales.png");

    await act(async () => {
      ws.triggerFrame({
        type: "consult",
        target_persona_id: FINANCE_ID,
        target_persona_name: "Finance",
        target_skill_id: "skill-9",
        status: "started",
      });
    });
    await act(async () => {
      ws.triggerFrame({
        type: "consult",
        target_persona_id: FINANCE_ID,
        target_persona_name: "Finance",
        target_skill_id: "skill-9",
        status: "success",
        tool_calls: 1,
      });
    });
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "The renewal is on track." });
    });

    await waitFor(() => expect(screen.getByText("consulted Finance")).toBeInTheDocument());
    // The pill still names the routed persona, not the consulted one.
    expect(screen.getByTestId("persona-indicator")).toHaveTextContent("Sales Ops Desk");
  });
});
