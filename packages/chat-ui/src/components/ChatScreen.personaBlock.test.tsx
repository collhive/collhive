/**
 * An EXISTING conversation with no
 * persona the caller can still reach — one that never had a selection (an
 * automation's unpinned delivery thread) or whose personas all dropped out —
 * cannot take a message (the server refuses it before storing anything), so
 * the composer is disabled with an inline notice instead of letting the
 * user send into it. A conversation with a live persona stays sendable.
 *
 * Sociable harness (copied from ChatScreen.deliveryThread.test.tsx): only
 * the WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import {
  DROPPED_OUT_NOTICE,
  MONITORING_NOTICE,
  NEVER_SELECTED_NOTICE,
  PlatformAdapterProvider,
  REPICK_ACTION_LABEL,
} from "@collhive/chat-core";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

const PERSONA = {
  id: "persona-so",
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 1,
  automations: [],
};

const CHIP = { id: "persona-so", name: "Sales Ops", icon_url: null };

const FINANCE = { ...PERSONA, id: "persona-fin", name: "Finance" };

const CONVERSATIONS: Record<
  string,
  { title: string; personas: unknown[]; is_monitoring?: boolean }
> = {
  "conv-never": { title: "Never had a persona", personas: [] },
  "conv-monitor": { title: "Automation run record", personas: [], is_monitoring: true },
  "conv-dropped": { title: "Every persona dropped out", personas: [{ ...CHIP, available: false }] },
  "conv-live": { title: "Still live", personas: [{ ...CHIP, available: true }] },
};

// Per-test overrides of a conversation's chips — what a PUT .../personas
// re-pick wrote. Reset in beforeEach.
let repicked: Record<string, unknown[]> = {};

function summary(id: string) {
  return {
    id,
    created_at: "2026-09-20T09:00:00Z",
    last_message_at: "2026-09-20T09:00:00Z",
    message_count: 1,
    title: CONVERSATIONS[id].title,
    pinned: false,
    personas: repicked[id] ?? CONVERSATIONS[id].personas,
    is_monitoring: CONVERSATIONS[id].is_monitoring ?? false,
    automation_id: null,
    automation_run_id: null,
    branched_from_automation_id: null,
    branched_from_automation_name: null,
  };
}

function detail(id: string) {
  return {
    ...summary(id),
    messages: [
      {
        sequence: 1,
        role: "assistant",
        content: `hello from ${id}`,
        created_at: "2026-09-20T09:00:00Z",
        trace_events: [],
        is_error: false,
        is_clarification: false,
        images: [],
        automation_run_id: null,
      },
    ],
  };
}

function makeFakeFetch() {
  const json = (data: unknown) =>
    Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
  return vi.fn().mockImplementation((url: string, init?: RequestInit) => {
    const repickMatch = url.match(/\/api\/conversations\/([^/]+)\/personas$/);
    if (repickMatch && init?.method === "PUT") {
      const ids: string[] = JSON.parse(String(init.body)).persona_ids;
      const chips = ids.map((pid) => ({
        ...(pid === FINANCE.id ? { id: FINANCE.id, name: FINANCE.name } : CHIP),
        icon_url: null,
        available: true,
      }));
      repicked[repickMatch[1]] = chips;
      return json({ personas: chips, turn_allowed: true });
    }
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
    // The sidebar's conversation groups: one group holding the
    // same conversations the flat list returns.
    if (url.includes("/api/conversations/groups")) {
      const rows = Object.keys(CONVERSATIONS).map(summary);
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
    if (url.includes("/api/conversations/")) {
      return json(detail(url.split("/api/conversations/")[1]));
    }
    if (url.includes("/api/conversations")) {
      return json(Object.keys(CONVERSATIONS).map(summary));
    }
    if (url.includes("/api/personas")) return json([PERSONA, FINANCE]);
    if (url.includes("/api/skills")) return json([]);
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

function renderChatScreen(adapter: PlatformAdapter) {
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
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  repicked = {};
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

async function openApp() {
  const user = userEvent.setup();
  globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
  renderChatScreen(makeAdapter());
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  return user;
}

async function openConversation(title: string) {
  const user = await openApp();
  await waitFor(() => expect(screen.getByText(title)).toBeTruthy());
  await user.click(screen.getByText(title));
  return user;
}

function composer(): HTMLTextAreaElement {
  return screen.getByRole("textbox") as HTMLTextAreaElement;
}

describe("ChatScreen — conversation with no reachable persona", () => {
  it("never had a persona: composer disabled with the 'no persona' notice", async () => {
    await openConversation("Never had a persona");
    await waitFor(() => expect(screen.getByTestId("persona-block-notice")).toBeTruthy());
    expect(screen.getByTestId("persona-block-notice").textContent).toBe(NEVER_SELECTED_NOTICE);
    expect(screen.getByTestId("persona-block-notice").textContent).not.toContain("any more");
    expect(composer().disabled).toBe(true);
    expect(composer().placeholder).toBe(NEVER_SELECTED_NOTICE);
  });

  it("every persona dropped out: composer disabled with the 'dropped out' notice", async () => {
    await openConversation("Every persona dropped out");
    await waitFor(() => expect(screen.getByTestId("persona-block-notice")).toBeTruthy());
    expect(screen.getByTestId("persona-block-notice").textContent).toBe(DROPPED_OUT_NOTICE);
    expect(composer().disabled).toBe(true);
  });

  // The strip used to repeat this sentence in its own
  // role="status" span, so it rendered twice (and broke Playwright strict mode).
  it("every persona dropped out: the notice is rendered exactly once", async () => {
    await openConversation("Every persona dropped out");
    await waitFor(() => expect(screen.getByTestId("persona-block-notice")).toBeTruthy());
    expect(screen.getAllByText(DROPPED_OUT_NOTICE)).toHaveLength(1);
    expect(
      screen.getAllByRole("status").filter((el) => el.textContent === DROPPED_OUT_NOTICE)
    ).toHaveLength(1);
  });

  // Apps/web/e2e/fixtures/login.ts treats a block notice as
  // the placeholder as "socket connected", which holds only because the
  // notice replaces the placeholder AFTER the socket opens.
  it("never had a persona, before the socket opens: placeholder says Connecting…, then the notice", async () => {
    const user = userEvent.setup();
    globalThis.fetch = makeFakeFetch() as unknown as typeof fetch;
    renderChatScreen(makeAdapter());
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await waitFor(() => expect(screen.getByText("Never had a persona")).toBeTruthy());
    await user.click(screen.getByText("Never had a persona"));
    await waitFor(() => expect(screen.getByTestId("persona-block-notice")).toBeTruthy());
    expect(composer().placeholder).toBe("Connecting…");
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });
    await waitFor(() => expect(composer().placeholder).toBe(NEVER_SELECTED_NOTICE));
  });

  it("a live persona keeps the composer enabled and shows no notice", async () => {
    await openConversation("Still live");
    await waitFor(() => expect(screen.getByText("hello from conv-live")).toBeTruthy());
    expect(screen.queryByTestId("persona-block-notice")).toBeNull();
    expect(composer().disabled).toBe(false);
  });

  // The notice offers the re-pick; picking a connected persona
  // PUTs the selection, the conversation is re-read and the composer opens.
  it.each([
    ["Every persona dropped out", "conv-dropped"],
    ["Never had a persona", "conv-never"],
  ])("%s: 'Pick a persona' re-picks and re-enables the composer", async (title, convId) => {
    const user = await openConversation(title);
    await waitFor(() => expect(screen.getByTestId("persona-repick-open")).toBeTruthy());
    expect(screen.getByTestId("persona-repick-open").textContent).toBe(REPICK_ACTION_LABEL);
    expect(composer().disabled).toBe(true);

    await user.click(screen.getByTestId("persona-repick-open"));
    const panel = screen.getByTestId("persona-repick-panel");
    expect(screen.queryByTestId("persona-repick-open")).toBeNull();
    const continueButton = () => screen.getByRole("button", { name: "Continue" });
    expect((continueButton() as HTMLButtonElement).disabled).toBe(true);
    await user.click(within(panel).getByRole("button", { name: /Finance/ }));
    expect((continueButton() as HTMLButtonElement).disabled).toBe(false);
    await user.click(continueButton());

    await waitFor(() => expect(screen.queryByTestId("persona-block-notice")).toBeNull());
    expect(screen.queryByTestId("persona-repick-panel")).toBeNull();
    expect(composer().disabled).toBe(false);
    // The old turn is still there.
    expect(screen.getByText(`hello from ${convId}`)).toBeTruthy();
    const puts = (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === "PUT"
    );
    expect(puts).toHaveLength(1);
    expect(puts[0][0]).toContain(`/api/conversations/${convId}/personas`);
    expect(JSON.parse(String((puts[0][1] as RequestInit).body))).toEqual({
      persona_ids: ["persona-fin"],
    });
  });

  it("Cancel closes the picker and leaves the conversation blocked", async () => {
    const user = await openConversation("Every persona dropped out");
    await waitFor(() => expect(screen.getByTestId("persona-repick-open")).toBeTruthy());
    await user.click(screen.getByTestId("persona-repick-open"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByTestId("persona-repick-panel")).toBeNull();
    expect(screen.getByTestId("persona-block-notice").textContent).toBe(DROPPED_OUT_NOTICE);
    expect(composer().disabled).toBe(true);
  });

  it("a live conversation offers no re-pick", async () => {
    await openConversation("Still live");
    await waitFor(() => expect(screen.getByText("hello from conv-live")).toBeTruthy());
    expect(screen.queryByTestId("persona-repick-open")).toBeNull();
  });

  // Decision 2026-09-29: an automation's monitoring conversation
  // (the run record) is read only — its own notice, no re-pick.
  it("monitoring conversation: read-only notice, composer disabled, no 'Pick a persona'", async () => {
    await openConversation("Automation run record");
    await waitFor(() => expect(screen.getByTestId("persona-block-notice")).toBeTruthy());
    expect(screen.getByTestId("persona-block-notice").textContent).toBe(MONITORING_NOTICE);
    expect(composer().disabled).toBe(true);
    expect(screen.queryByTestId("persona-repick-open")).toBeNull();
    expect(screen.queryByText(REPICK_ACTION_LABEL)).toBeNull();
  });
});
