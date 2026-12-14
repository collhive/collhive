/**
 * Sociable tests for "Branch into new conversation".
 *
 * Drives the real ChatScreen -> RunDivider -> api-client.branchFromRun ->
 * useConversations/useConversation path with only the WebSocket and fetch
 * seams faked (same harness as ChatScreen.runDivider.test.tsx). Verifies
 * that clicking the divider's "Branch" button POSTs the right body to
 * /api/conversations/branch-from-run and navigates to the returned
 * conversation (its messages replace the currently-viewed ones, and it
 * shows up in the sidebar with its breadcrumb).
 *
 * Seams mocked: global WebSocket (transport), global fetch (HTTP).
 * Internal collaborators (ChatScreen, useChatSession, useConversations,
 * useConversation, RunDivider, ConversationsSidebar, ConversationListItem)
 * are all real.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { getLastConversation, PlatformAdapterProvider } from "@collhive/chat-core";
import { act, render, screen, waitFor } from "@testing-library/react";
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
    sequence: 1,
    role: "user",
    content: "Summarise my unread emails",
    created_at: "2026-07-14T08:00:00Z",
    images: [],
    automation_run_id: "run-1",
  },
  {
    sequence: 2,
    role: "assistant",
    content: "You have 3 unread emails.",
    created_at: "2026-07-14T08:00:02Z",
    images: [],
    automation_run_id: "run-1",
  },
];

const branchMessages = [
  {
    sequence: 1,
    role: "user",
    content: "Summarise my unread emails",
    created_at: "2026-07-14T08:00:00Z",
    images: [],
    automation_run_id: null,
  },
  {
    sequence: 2,
    role: "assistant",
    content: "You have 3 unread emails.",
    created_at: "2026-07-14T08:00:02Z",
    images: [],
    automation_run_id: null,
  },
];

function makeFakeFetch(branchPostSpy: (body: unknown) => void) {
  let branched = false;

  function currentList() {
    const list = [
      {
        id: SOURCE_ID,
        created_at: "2026-07-14T08:00:00Z",
        last_message_at: "2026-07-14T08:00:05Z",
        message_count: sourceMessages.length,
        title: "Daily Digest",
        pinned: false,
        automation_id: "automation-1",
      },
    ];
    if (branched) {
      list.unshift({
        id: BRANCH_ID,
        created_at: "2026-07-18T09:00:00Z",
        last_message_at: "2026-07-18T09:00:00Z",
        message_count: branchMessages.length,
        title: "Branched: Daily Digest",
        pinned: false,
        automation_id: null,
        branched_from_automation_id: "automation-1",
        branched_from_automation_name: "Daily Digest",
        // biome-ignore lint/suspicious/noExplicitAny: test fixture shape widening
      } as any);
    }
    return list;
  }

  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const tenantConfig = {
      detailed_view_mode: "default_off",
      app_display_name: "CollHive",
      welcome_message: null,
      support_email: null,
    };
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(new Response(JSON.stringify(tenantConfig), { status: 200 }));
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", role: "user" }),
          { status: 200 }
        )
      );
    }
    // The sidebar's conversation groups: one group holding the
    // same conversations the flat list returns.
    if (url.includes("/api/conversations/groups")) {
      const rows = currentList();
      return Promise.resolve(
        new Response(
          JSON.stringify([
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
          ]),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/conversations/branch-from-run")) {
      const body = init?.body ? JSON.parse(init.body as string) : null;
      branchPostSpy(body);
      branched = true;
      return Promise.resolve(
        new Response(
          JSON.stringify({ conversation_id: BRANCH_ID, title: "Branched: Daily Digest" }),
          { status: 201 }
        )
      );
    }
    if (url.includes(`/api/conversations/${BRANCH_ID}`)) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: BRANCH_ID,
            created_at: "2026-07-18T09:00:00Z",
            last_message_at: "2026-07-18T09:00:00Z",
            message_count: branchMessages.length,
            title: "Branched: Daily Digest",
            pinned: false,
            automation_id: null,
            branched_from_automation_id: "automation-1",
            branched_from_automation_name: "Daily Digest",
            messages: branchMessages,
          }),
          { status: 200 }
        )
      );
    }
    if (url.includes(`/api/conversations/${SOURCE_ID}`)) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: SOURCE_ID,
            created_at: "2026-07-14T08:00:00Z",
            last_message_at: "2026-07-14T08:00:05Z",
            message_count: sourceMessages.length,
            title: "Daily Digest",
            pinned: false,
            automation_id: "automation-1",
            messages: sourceMessages,
          }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/conversations")) {
      const list = currentList();
      return Promise.resolve(new Response(JSON.stringify(list), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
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

function renderChatScreen(branchPostSpy: (body: unknown) => void) {
  const adapter = makeAdapter();
  globalThis.fetch = makeFakeFetch(branchPostSpy) as unknown as typeof fetch;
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
// Tests
// ---------------------------------------------------------------------------

describe("ChatScreen — branch run into new conversation", () => {
  it("clicking Branch posts source_conversation_id + automation_run_id and navigates to the new conversation", async () => {
    const branchPostSpy = vi.fn();
    renderChatScreen(branchPostSpy);

    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => {
      expect(screen.getByTestId("run-divider")).toBeInTheDocument();
    });

    const branchButton = screen.getByRole("button", { name: "Branch" });
    await act(async () => {
      branchButton.click();
    });

    await waitFor(() => {
      expect(branchPostSpy).toHaveBeenCalledWith({
        source_conversation_id: SOURCE_ID,
        automation_run_id: "run-1",
      });
    });

    // Navigated: the new conversation's messages are now on screen, and its
    // sidebar entry (with the branch breadcrumb) is visible.
    await waitFor(() => {
      expect(screen.getByText("Branched from Daily Digest")).toBeInTheDocument();
    });
    // The branch is the conversation a reload reopens.
    expect(getLastConversation("u1")).toBe(BRANCH_ID);
  });
});
