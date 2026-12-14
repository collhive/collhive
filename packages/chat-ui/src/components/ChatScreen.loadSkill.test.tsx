/**
 * Sociable, ChatScreen-level tests for the Workforce sidebar's "load a
 * skill" contract: clicking a skill's
 * `load ↵` affordance (1) starts a new conversation pinned to the skill's
 * persona via the first-turn `persona_ids` mechanism, (2) attaches the
 * skill to the composer as an INVOKED skill (the `/`
 * picker's chip — the next send carries its `skill_id`, one turn) and
 * focuses the composer, and (3) shows
 * a dismissible `<skill> expects · <hint>` line above the composer only
 * when the skill declared one. Also covers the "+ New automation"
 * entrypoint and the default-expanded persona following the open
 * conversation's selection.
 *
 * Drives the real ChatScreen -> useChatSession -> useChatEngine ->
 * usePersonas/useSkills/useConversations/useConversation stack; only the
 * global WebSocket and fetch are faked (same harness shape as
 * ChatScreen.personaSelection.test.tsx / ChatScreen.automationsNav.test.tsx).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  // Frames the ChatScreen -> useChatEngine stack actually sent — used by
  // the mid-conversation test below to assert the real send-turn
  // frame's shape (same pattern as
  // ChatScreen.personaSelection.test.tsx's FakeWebSocket).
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
}

const PERSONA_ID = "persona-sales-ops";
const OTHER_PERSONA_ID = "persona-support";
const SKILL_WITH_EXPECTS = {
  id: "skill-1",
  name: "book-a-meeting",
  display_name: "Book a meeting",
  description: null,
  persona_ids: [PERSONA_ID],
  expects: "attendees + a time frame",
};
const SKILL_NO_EXPECTS = {
  id: "skill-2",
  name: "prep-account-brief",
  display_name: "Prep account brief",
  description: null,
  persona_ids: [PERSONA_ID],
  expects: null,
};

function makeFakeFetch(
  opts: {
    conversations?: unknown[];
    conversationDetail?: unknown;
    extraPersona?: boolean;
    bothOffer?: boolean;
  } = {}
) {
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
    if (url.includes("/api/skills")) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            opts.bothOffer
              ? { ...SKILL_WITH_EXPECTS, persona_ids: [PERSONA_ID, OTHER_PERSONA_ID] }
              : SKILL_WITH_EXPECTS,
            SKILL_NO_EXPECTS,
          ]),
          { status: 200 }
        )
      );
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
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: PERSONA_ID,
              name: "Sales Ops",
              description: null,
              icon_url: null,
              skill_count: 2,
            },
            ...(opts.extraPersona
              ? [
                  {
                    id: OTHER_PERSONA_ID,
                    name: "Support",
                    description: null,
                    icon_url: null,
                    skill_count: 0,
                  },
                ]
              : []),
          ]),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (/\/api\/conversations\/[^/]+$/.test(url)) {
      return Promise.resolve(
        new Response(JSON.stringify(opts.conversationDetail), { status: 200 })
      );
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(
        new Response(JSON.stringify(opts.conversations ?? []), { status: 200 })
      );
    }
    if (url.includes("/api/automations")) {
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

function renderChatScreen(
  opts: {
    conversations?: unknown[];
    conversationDetail?: unknown;
    extraPersona?: boolean;
    bothOffer?: boolean;
  } = {}
) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(opts) as unknown as typeof fetch;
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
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

async function openWs() {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
}

const skillRowName = (displayName: string) =>
  new RegExp(
    `^(Use skill ${displayName} in this conversation|Start a new chat with skill ${displayName})$`
  );

async function loadSkill(displayName: string) {
  const { fireEvent } = await import("@testing-library/react");
  // The whole row is the button (named by what it will do).
  fireEvent.click(await screen.findByRole("button", { name: skillRowName(displayName) }));
}

/** The sidebar's own collapsed persona row — disambiguated from the
 * "Start a conversation" picker's card of the same name (both render
 * "Sales Ops" when no conversation is open yet). */
async function expandSidebarPersona(name: string) {
  await screen.findAllByText(name);
  const { fireEvent } = await import("@testing-library/react");
  // An open card's header now toggles, so only click a row that is collapsed.
  const row = screen.queryByRole("button", { name: `Expand persona ${name}` });
  if (row) fireEvent.click(row);
  else expect(screen.getByRole("button", { name: `Collapse persona ${name}` })).toBeInTheDocument();
}

describe("ChatScreen — Workforce sidebar load-a-skill", () => {
  it("loading a skill with an expects hint pins a new conversation to the persona, attaches the skill chip, and shows the dismissible hint", async () => {
    renderChatScreen();
    await openWs();

    // The persona starts expanded — no conversation is open yet, so nothing
    // is pinned/scoped and the sidebar has nothing else to default to; here
    // it's reached via the "Start a conversation" picker instead, so expand
    // it by clicking the sidebar's collapsed persona row directly.
    await expandSidebarPersona("Sales Ops");

    await loadSkill("Book a meeting");

    const textarea = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Book a meeting");
    expect(document.activeElement).toBe(textarea);
    expect(screen.getByTestId("skill-hint").textContent).toBe(
      "Book a meeting expects · attendees + a time frame"
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Collapse persona Sales Ops", expanded: true })
      ).toBeInTheDocument()
    );
  });

  it("loading a skill with no expects hint attaches the chip and shows no hint line", async () => {
    renderChatScreen();
    await openWs();

    await expandSidebarPersona("Sales Ops");

    await loadSkill("Prep account brief");

    const textarea = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Prep account brief");
    expect(screen.queryByTestId("skill-hint")).not.toBeInTheDocument();
  });

  it('clicking "+ New automation" in the expanded persona card opens AutomationsScreen', async () => {
    renderChatScreen();
    await openWs();

    await expandSidebarPersona("Sales Ops");

    const { fireEvent } = await import("@testing-library/react");
    fireEvent.click(await screen.findByRole("button", { name: /^New automation on / }));

    // The screen opens in the main panel and the sidebar stays.
    await waitFor(() => expect(screen.getByTestId("chat-panel-screen")).toBeInTheDocument());
    expect(screen.getByText("Personas")).toBeInTheDocument();
  });

  it("the default-expanded persona follows the open conversation's own selection", async () => {
    const conversation = {
      id: "conv-1",
      created_at: "2026-09-01T00:00:00Z",
      last_message_at: "2026-09-01T00:00:00Z",
      message_count: 1,
      title: "Existing conversation",
      pinned: false,
      automation_id: null,
      personas: [{ id: PERSONA_ID, name: "Sales Ops", icon_url: null, available: true }],
    };
    const detail = {
      ...conversation,
      messages: [],
    };
    renderChatScreen({ conversations: [conversation], conversationDetail: detail });
    await openWs();

    // The persona is expanded by default (its Skills sub-list renders)
    // without any click — because THIS conversation is already pinned to
    // it, per the "which persona is expanded" rule.
    await waitFor(() => expect(screen.getByText("Book a meeting")).toBeInTheDocument());
  });

  function conversationWith(personaId: string, personaName: string, more: [string, string][] = []) {
    const conversation = {
      id: "conv-1",
      created_at: "2026-09-01T00:00:00Z",
      last_message_at: "2026-09-01T00:00:01Z",
      message_count: 2,
      title: "Existing conversation",
      pinned: false,
      automation_id: null,
      personas: [[personaId, personaName] as [string, string], ...more].map(([id, name]) => ({
        id,
        name,
        icon_url: null,
        available: true,
      })),
    };
    const detail = {
      ...conversation,
      messages: [
        {
          sequence: 1,
          role: "user",
          content: "What's on my calendar today?",
          created_at: "2026-09-01T00:00:00Z",
          images: [],
          automation_run_id: null,
        },
        {
          sequence: 2,
          role: "assistant",
          content: "You have 2 meetings today.",
          created_at: "2026-09-01T00:00:01Z",
          images: [],
          automation_run_id: null,
        },
      ],
    };
    return { conversation, detail };
  }

  it("in a conversation with the card's persona, a click loads the skill IN PLACE: chip + hint, thread and composer text kept, next send continues the conversation", async () => {
    const { conversation, detail } = conversationWith(PERSONA_ID, "Sales Ops");
    renderChatScreen({ conversations: [conversation], conversationDetail: detail });
    await openWs();
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    await waitFor(() => expect(screen.getByText("You have 2 meetings today.")).toBeInTheDocument());

    const { fireEvent } = await import("@testing-library/react");
    const textarea = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "with Anna" } });

    // The row is the button, named by what it does; there is no `load` button.
    expect(
      screen.getByRole("button", { name: "Use skill Book a meeting in this conversation" })
    ).toHaveAttribute("title", "Use skill Book a meeting in this conversation");
    expect(screen.queryByText("load")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Load skill/ })).not.toBeInTheDocument();

    await loadSkill("Book a meeting");

    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Book a meeting");
    expect(screen.getByTestId("skill-hint").textContent).toBe(
      "Book a meeting expects · attendees + a time frame"
    );
    // The thread stays and so does what was typed; the composer has focus.
    expect(screen.getByText("You have 2 meetings today.")).toBeInTheDocument();
    expect(textarea.value).toBe("with Anna");
    await waitFor(() => expect(document.activeElement).toBe(textarea));

    // Loading a skill with no hint replaces the previous hint.
    await loadSkill("Prep account brief");
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Prep account brief");
    expect(screen.queryByTestId("skill-hint")).not.toBeInTheDocument();
    await loadSkill("Book a meeting");

    await act(async () => {
      screen.getByLabelText("Send").click();
    });
    const prompts = () => ws.sentFrames.filter((f) => "message" in f);
    await waitFor(() => expect(prompts()).toHaveLength(1));
    // The same conversation, the skill on that one turn.
    expect(prompts()[0].conversation_id).toBe("conv-1");
    expect(prompts()[0].skill_id).toBe(SKILL_WITH_EXPECTS.id);
    expect(prompts()[0].message).toBe("with Anna");
  });

  it("the chip names the persona the turn runs as: the first selected persona offering the skill, even when clicked on the other's card", async () => {
    const { conversation, detail } = conversationWith(PERSONA_ID, "Sales Ops", [
      [OTHER_PERSONA_ID, "Support"],
    ]);
    renderChatScreen({
      conversations: [conversation],
      conversationDetail: detail,
      extraPersona: true,
      bothOffer: true,
    });
    await openWs();
    await waitFor(() => expect(screen.getByText("You have 2 meetings today.")).toBeInTheDocument());
    await expandSidebarPersona("Support");
    const { fireEvent } = await import("@testing-library/react");
    const rows = await screen.findAllByRole("button", {
      name: "Use skill Book a meeting in this conversation",
    });
    expect(rows).toHaveLength(2);
    // The second card is Support's.
    fireEvent.click(rows[1]);
    const chip = screen.getByTestId("invoked-skill-chip").textContent;
    expect(chip).toContain("Book a meeting");
    expect(chip).toContain("Sales Ops");
    expect(chip).not.toContain("Support");
  });

  it("in a conversation with ANOTHER persona, a click on this card's skill starts a new chat with the card's persona and the skill, no conversation_id", async () => {
    const { conversation, detail } = conversationWith(OTHER_PERSONA_ID, "Support");
    renderChatScreen({
      conversations: [conversation],
      conversationDetail: detail,
      extraPersona: true,
    });
    await openWs();
    const ws = FakeWebSocket.lastInstance as FakeWebSocket;
    await waitFor(() => expect(screen.getByText("You have 2 meetings today.")).toBeInTheDocument());

    await expandSidebarPersona("Sales Ops");
    // The row says what it will do.
    expect(
      await screen.findByRole("button", { name: "Start a new chat with skill Book a meeting" })
    ).toHaveAttribute("title", "Start a new chat with skill Book a meeting");
    await loadSkill("Book a meeting");

    const textarea = (await screen.findByPlaceholderText("Message…")) as HTMLTextAreaElement;
    expect(screen.getByTestId("invoked-skill-chip").textContent).toContain("Book a meeting");
    expect(screen.getByTestId("skill-hint").textContent).toBe(
      "Book a meeting expects · attendees + a time frame"
    );
    expect(screen.queryByText("You have 2 meetings today.")).not.toBeInTheDocument();

    const { fireEvent } = await import("@testing-library/react");
    fireEvent.change(textarea, { target: { value: "with Anna, next week" } });
    await act(async () => {
      screen.getByLabelText("Send").click();
    });
    const prompts = () => ws.sentFrames.filter((f) => "message" in f);
    await waitFor(() => expect(prompts()).toHaveLength(1));
    expect(prompts()[0].persona_ids).toEqual([PERSONA_ID]);
    expect(prompts()[0].conversation_id).toBeUndefined();
    expect(prompts()[0].skill_id).toBe(SKILL_WITH_EXPECTS.id);
  });
});
