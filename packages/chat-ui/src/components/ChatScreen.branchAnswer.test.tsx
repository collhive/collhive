/**
 * Sociable tests for "Branch" under an answer.
 *
 * Drives the real ChatScreen -> MessageBubble -> MessageMenu ->
 * api-client.branchFromAnswer -> useConversations/useConversation path with only
 * the WebSocket and fetch seams faked (same harness as ChatScreen.branchRun).
 * Verifies that choosing Branch in an answer's ⋯ menu POSTs the answer's message
 * id to /api/conversations/{id}/branch, opens the returned conversation, and that
 * the sidebar row says "Branched from <the source's title>"; and that a refusal
 * is told under the answer.
 *
 * Seams mocked: global WebSocket (transport), global fetch (HTTP).
 * Internal collaborators (ChatScreen, useChatSession, useConversations,
 * useConversation, RunDivider, ConversationsSidebar, ConversationListItem)
 * are all real.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { getLastConversation, PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket — identical minimal fake to other chat-ui tests
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(_data: string) {}
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

// ---------------------------------------------------------------------------
// Fake fetch — stateful: a successful branch POST adds a new conversation to
// the list the next GET /api/conversations returns, mirroring the real
// backend's effect.
// ---------------------------------------------------------------------------

const SOURCE_ID = "conv-1";
const BRANCH_ID = "conv-2";

const sourceMessages = [
  {
    id: "m-1",
    sequence: 1,
    role: "user",
    content: "What is due?",
    created_at: "2026-07-14T08:00:00Z",
    images: [],
  },
  {
    id: "m-2",
    sequence: 2,
    role: "assistant",
    content: "Two items **due**.",
    created_at: "2026-07-14T08:00:02Z",
    images: [],
  },
];

function makeFakeFetch(branchPost: (body: unknown) => Response) {
  let branched = false;

  function currentList() {
    const list: Record<string, unknown>[] = [
      {
        id: SOURCE_ID,
        created_at: "2026-07-14T08:00:00Z",
        last_message_at: "2026-07-14T08:00:05Z",
        message_count: sourceMessages.length,
        title: "Quarterly plan",
        pinned: false,
      },
    ];
    if (branched) {
      list.unshift({
        id: BRANCH_ID,
        created_at: "2026-07-18T09:00:00Z",
        last_message_at: "2026-07-18T09:00:00Z",
        message_count: 2,
        title: "Quarterly plan (branch)",
        pinned: false,
        branched_from_conversation_id: SOURCE_ID,
        branched_from_conversation_title: "Quarterly plan",
      });
    }
    return list;
  }

  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const json = (body: unknown, status = 200) =>
      Promise.resolve(new Response(JSON.stringify(body), { status }));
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
    if (url.includes("/api/conversations/groups")) {
      const rows = currentList();
      return json([
        {
          key: "other",
          kind: "other",
          name: "Other conversations",
          persona_ids: [],
          total: rows.length,
          deletable_count: rows.length,
          conversations: rows,
          next_cursor: null,
        },
      ]);
    }
    if (url.includes(`/api/conversations/${SOURCE_ID}/branch`)) {
      const body = init?.body ? JSON.parse(init.body as string) : null;
      const res = branchPost(body);
      if (res.status === 201) branched = true;
      return Promise.resolve(res);
    }
    if (url.includes(`/api/conversations/${BRANCH_ID}`)) {
      return json({
        id: BRANCH_ID,
        created_at: "2026-07-18T09:00:00Z",
        last_message_at: "2026-07-18T09:00:00Z",
        message_count: 2,
        title: "Quarterly plan (branch)",
        pinned: false,
        branched_from_conversation_id: SOURCE_ID,
        branched_from_conversation_title: "Quarterly plan",
        messages: sourceMessages.map((m) => ({ ...m, id: `b-${m.id}` })),
      });
    }
    if (url.includes(`/api/conversations/${SOURCE_ID}`)) {
      return json({
        id: SOURCE_ID,
        created_at: "2026-07-14T08:00:00Z",
        last_message_at: "2026-07-14T08:00:05Z",
        message_count: sourceMessages.length,
        title: "Quarterly plan",
        pinned: false,
        messages: sourceMessages,
      });
    }
    if (url.includes("/api/conversations")) {
      return json(currentList());
    }
    return json({ detail: "not found" }, 404);
  });
}

function makeAdapter(overrides: Partial<PlatformAdapter> = {}): PlatformAdapter {
  return {
    getAuthToken: () => Promise.resolve("test-token"),
    onAuthChange: (_cb) => () => {},
    openOAuthPopup: (_url) => Promise.resolve({ closed: true as const, success: true }),
    getDeclinedConsents: () => Promise.resolve({}),
    setDeclinedConsent: () => Promise.resolve(),
    clearDeclinedConsent: () => Promise.resolve(),
    getWorkspaceUrl: () => "http://localhost:8000",
    ...overrides,
  };
}

function renderChatScreen(branchPost: (body: unknown) => Response) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(branchPost) as unknown as typeof fetch;
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  }
  return render(
    <Wrapper>
      <ChatScreen onSignOut={vi.fn()} />
    </Wrapper>
  );
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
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

async function openAnswerMenu() {
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  const menu = await screen.findByTestId("answer-menu");
  await userEvent.click(within(menu).getByRole("button", { name: "Message options" }));
}

describe("ChatScreen — branch under an answer", () => {
  it("posts the answer's message id and opens the new conversation with its breadcrumb", async () => {
    const posted = vi.fn();
    renderChatScreen((body) => {
      posted(body);
      return new Response(
        JSON.stringify({ conversation_id: BRANCH_ID, title: "Quarterly plan (branch)" }),
        { status: 201 }
      );
    });
    await openAnswerMenu();
    await userEvent.click(screen.getByRole("menuitem", { name: "Branch" }));

    await waitFor(() => expect(posted).toHaveBeenCalledWith({ message_id: "m-2" }));
    await waitFor(() => {
      expect(screen.getByText("Branched from Quarterly plan")).toBeInTheDocument();
    });
    expect(getLastConversation("u1")).toBe(BRANCH_ID);
  });

  it("says so under the answer when the server refuses, and stays in the conversation", async () => {
    renderChatScreen(
      () =>
        new Response(JSON.stringify({ detail: { code: "answer_failed", message: "no" } }), {
          status: 409,
        })
    );
    await openAnswerMenu();
    await userEvent.click(screen.getByRole("menuitem", { name: "Branch" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This answer cannot be branched.");
    expect(getLastConversation("u1")).not.toBe(BRANCH_ID);
  });
});
