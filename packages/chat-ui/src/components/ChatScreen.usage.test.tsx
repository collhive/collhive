/**
 * The conversation ⋯ menu's "Usage" in the shared chat screen:
 * offered only when `/api/me` says the user may see usage, opening the
 * conversation's usage from `GET /api/conversations/{id}/usage`. Drives the
 * real ChatScreen -> sidebar path; only the WebSocket and fetch seams are faked.
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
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
  seenFrames() {
    return this.sent.filter((f) => f.type === "conversation_seen");
  }
}

let LIST: ConversationSummary[] = [];
// Personas the fake `/api/personas` lists; with any, LIST is their one persona group.
let PERSONAS: { id: string; name: string }[] = [];
let listFetches = 0;
const NONE = { model: false, tokens: false, cost: false };
let ME_USAGE: { model: boolean; tokens: boolean; cost: boolean } = NONE;
const usageFetches: string[] = [];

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
      return json({
        id: "u1",
        email: "u@test.com",
        display_name: "Test",
        role: "user",
        usage: ME_USAGE,
      });
    }
    if (url.includes("/usage")) {
      usageFetches.push(url);
      return json({
        input_tokens: 30000,
        output_tokens: 8000,
        total_tokens: 38000,
        tokens_partial: false,
        cost_usd: "0.21000000",
        cost_partial: false,
        models: [
          {
            model_id: "m1",
            model: "Big",
            calls: 3,
            input_tokens: 30000,
            output_tokens: 8000,
            cost_usd: "0.21000000",
            cost_partial: false,
          },
        ],
      });
    }
    const detail = url.match(/\/api\/conversations\/([^/?]+)$/);
    if (detail && !["groups"].includes(detail[1])) {
      const row = LIST.find((c) => c.id === detail[1]);
      return json({ ...row, is_monitoring: false, messages: [], active_turn: null });
    }
    if (url.includes("/api/conversations/groups")) {
      listFetches += 1;
      if (PERSONAS.length > 0) {
        const [p] = PERSONAS;
        return json([
          makeGroup({
            key: `p:${p.id}`,
            kind: "persona",
            name: p.name,
            persona_ids: [p.id],
            conversations: LIST,
          }),
        ]);
      }
      return json(LIST.length > 0 ? [makeGroup({ conversations: LIST })] : []);
    }
    if (url.includes("/api/conversations")) {
      return json(LIST);
    }
    if (url.endsWith("/api/personas") && PERSONAS.length > 0) {
      return json(
        PERSONAS.map((p) => ({
          ...p,
          description: null,
          icon_url: null,
          skill_count: 0,
          automations: [],
        }))
      );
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

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  localStorage.clear();
  LIST = [];
  PERSONAS = [];
  listFetches = 0;
  ME_USAGE = NONE;
  usageFetches.length = 0;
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

async function boot(waitForTitle: string) {
  render(
    <PlatformAdapterProvider adapter={makeAdapter()}>
      <ChatScreen onSignOut={vi.fn()} />
    </PlatformAdapterProvider>
  );
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  await waitFor(() => expect(screen.getByText(waitForTitle)).toBeTruthy());
}

describe("ChatScreen - a conversation's Usage", () => {
  it("offers no ⋯ menu to a user who may see no usage", async () => {
    LIST = [makeConversation({ id: "a", title: "Q3 plan" })];
    await boot("Q3 plan");
    await userEvent.hover(screen.getByText("Q3 plan"));
    expect(screen.queryByRole("button", { name: "Conversation options" })).toBeNull();
  });

  it("offers no ⋯ menu to a user who sees only the model names", async () => {
    ME_USAGE = { model: true, tokens: false, cost: false };
    LIST = [makeConversation({ id: "a", title: "Q3 plan" })];
    await boot("Q3 plan");
    await userEvent.hover(screen.getByText("Q3 plan"));
    expect(screen.queryByRole("button", { name: "Conversation options" })).toBeNull();
  });

  it.each([
    ["tokens", { model: false, tokens: true, cost: false }],
    ["cost", { model: false, tokens: false, cost: true }],
    ["tokens and cost", { model: true, tokens: true, cost: true }],
  ])("opens the usage for a %s viewer", async (_name, boxes) => {
    ME_USAGE = boxes;
    LIST = [makeConversation({ id: "a", title: "Q3 plan" })];
    await boot("Q3 plan");
    await waitFor(() => expect(screen.getByText("Q3 plan")).toBeTruthy());
    await userEvent.hover(screen.getByText("Q3 plan"));
    await userEvent.click(await screen.findByRole("button", { name: "Conversation options" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Usage" }));
    await waitFor(() => expect(screen.getByTestId("usage-total")).toBeTruthy());
    expect(usageFetches.some((u) => u.endsWith("/api/conversations/a/usage"))).toBe(true);
    expect(screen.getByTestId("usage-model-row").textContent).toContain("Big");
  });
});
