/**
 * A reloaded prompt whose turn runs on another device or tab,
 * in the real ChatScreen -> useChatSession -> useChatEngine ->
 * MessageBubble path: "last seen alive" while it runs with no ↻ Retry, and
 * the stopped line with ↻ Retry once the server says its heartbeat is
 * stale. Only the WebSocket and fetch seams are faked.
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
  readonly sent: Record<string, unknown>[] = [];
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  triggerOpen() {
    this.onopen?.(new Event("open"));
  }
}

const CONV_ID = "conv-1";

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  isError = false,
  retry: {
    allowed: boolean;
    running?: boolean;
    heartbeat_age_ms?: number | null;
    wrote_tools: string[] | null;
  } | null = null
) {
  return {
    retry,
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: isError,
    is_clarification: false,
    images: [],
    automation_run_id: null,
  };
}

// A prompt with no reply whose turn runs (or ran) on another device.
function messages(retry: Parameters<typeof message>[4]) {
  return [
    message(1, "user", "first question"),
    message(2, "assistant", "first answer"),
    message(3, "user", "long question", false, retry),
  ];
}
const RUNNING = {
  allowed: false,
  running: true,
  heartbeat_age_ms: 20_000,
  wrote_tools: null,
};
const STOPPED = { allowed: true, running: false, heartbeat_age_ms: 840_000, wrote_tools: null };
let MESSAGES = messages(RUNNING);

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
    if (url.includes(`/api/conversations/${CONV_ID}`)) {
      return json({
        id: CONV_ID,
        created_at: "2026-10-06T10:00:00Z",
        last_message_at: "2026-10-06T10:00:00Z",
        message_count: MESSAGES.length,
        title: "Billing",
        personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        is_monitoring: false,
        messages: MESSAGES,
      });
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return json([
        {
          id: CONV_ID,
          created_at: "2026-10-06T10:00:00Z",
          last_message_at: "2026-10-06T10:00:00Z",
          message_count: MESSAGES.length,
          title: "Billing",
          pinned: false,
          personas: [{ id: "p1", name: "Finance", icon_url: null, available: true }],
        },
      ]);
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

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  MESSAGES = messages(RUNNING);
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

async function renderLoaded() {
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={makeAdapter()}>{children}</PlatformAdapterProvider>;
  }
  render(
    <Wrapper>
      <ChatScreen onSignOut={vi.fn()} />
    </Wrapper>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText("first answer")).toBeTruthy());
}

// The first attempt failed; a ↻ Retry of it runs (or ran) elsewhere.
function failedThen(retry: Parameters<typeof message>[4]) {
  return [
    message(1, "user", "first question"),
    message(2, "assistant", "first answer"),
    message(3, "user", "long question", false, retry),
    message(4, "assistant", "The AI model is temporarily unavailable.", true),
  ];
}

describe("ChatScreen — a turn running elsewhere", () => {
  it("running: last seen alive, and no Retry", async () => {
    await renderLoaded();
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(
      /^Still working on another device or tab — last seen alive \d+ s ago$/
    );
    expect(screen.getByTestId("last-seen-alive-announce").textContent).toBe(
      "Still working on another device or tab"
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("stopped: the stopped line, and Retry", async () => {
    MESSAGES = messages(STOPPED);
    await renderLoaded();
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(
      /^This answer stopped — last seen alive 14 min( \d+ s)? ago$/
    );
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
  });

  it("a retry of a failed prompt running elsewhere: last seen alive, and no Retry", async () => {
    MESSAGES = failedThen({ ...RUNNING, heartbeat_age_ms: 5_000 });
    await renderLoaded();
    expect(screen.getByText("The AI model is temporarily unavailable.")).toBeTruthy();
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(
      /^Still working on another device or tab — last seen alive \d+ s ago$/
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("…and once stopped, one Retry, on that attempt", async () => {
    MESSAGES = failedThen({ ...STOPPED, heartbeat_age_ms: 125_000 });
    await renderLoaded();
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(
      /^This answer stopped — last seen alive 2 min \d+ s ago$/
    );
    expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
  });
});
