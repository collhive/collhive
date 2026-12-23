/**
 * The header's DEBUG toggle renders only for a user holding the per-user
 * debug grant — `/api/me`'s `can_debug`. Being the dev-bypass
 * seed (`is_dev_seed`) or an admin is not enough: the backend gates the
 * payloads on the same flag and nothing else.
 *
 * Sociable: the real ChatScreen -> useChatSession path, with only the
 * WebSocket and fetch seams faked (same fakes as the other ChatScreen.*
 * tests in this directory).
 */

import type { PlatformAdapter } from "@collhive/chat-core";
import { PlatformAdapterProvider } from "@collhive/chat-core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ChatScreen from "./ChatScreen";

// ---------------------------------------------------------------------------
// FakeWebSocket — identical minimal fake to other ChatScreen tests
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  static instances = 0;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
    FakeWebSocket.instances += 1;
  }

  send(data: string) {
    this.sentFrames.push(JSON.parse(data));
  }
  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

const PERSONA = {
  id: "persona-1",
  name: "Sales Ops",
  description: null,
  icon_url: null,
  skill_count: 1,
  servers: [
    {
      mcp_server_id: "srv-crm",
      display_name: "CRM",
      tools: [{ name: "lookup", description: null, restricted: false }],
    },
  ],
};

// ---------------------------------------------------------------------------
// Fake fetch — satisfies the HTTP init calls + the Automations endpoints
// AutomationsScreen calls on mount.
// ---------------------------------------------------------------------------

function makeFakeFetch(me: Record<string, unknown>) {
  return vi.fn().mockImplementation((url: string) => {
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
          JSON.stringify({ id: "u1", email: "u@test.com", display_name: "Test", ...me }),
          { status: 200 }
        )
      );
    }
    if (url.includes("/api/personas")) {
      return Promise.resolve(new Response(JSON.stringify([PERSONA]), { status: 200 }));
    }
    if (url.includes("/api/skills")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    // The sidebar's conversation groups — none in this test.
    if (url.includes("/api/conversations/groups")) {
      return Promise.resolve(new Response("[]", { status: 200 }));
    }
    if (url.includes("/api/conversations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations/blocks")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    if (url.includes("/api/automations")) {
      return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Minimal adapter builder — a real object with required methods
// ---------------------------------------------------------------------------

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

function renderChatScreen(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  }
  const result = render(
    <Wrapper>
      <ChatScreen onSignOut={onSignOut} />
    </Wrapper>
  );
  return { ...result, onSignOut };
}

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  FakeWebSocket.instances = 0;
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

async function renderWithMe(me: Record<string, unknown>) {
  globalThis.fetch = makeFakeFetch(me) as unknown as typeof fetch;
  renderChatScreen(makeAdapter());
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });
  // /api/me has resolved once the account button shows the display name.
  await waitFor(() => expect(screen.getByRole("button", { name: /test/i })).toBeTruthy());
}

describe("ChatScreen — the DEBUG toggle follows /api/me can_debug", () => {
  it("renders for a user holding the grant", async () => {
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: true });
    const label = screen.getByText("DEBUG");
    expect(label.parentElement?.querySelector('[role="switch"]')).toBeTruthy();
  });

  it("does not render for the dev-bypass seed without the grant", async () => {
    await renderWithMe({ role: "admin", is_dev_seed: true, can_debug: false });
    expect(screen.queryByText("DEBUG")).toBeNull();
  });

  it("does not render for an ordinary admin", async () => {
    await renderWithMe({ role: "admin", is_dev_seed: false, can_debug: false });
    expect(screen.queryByText("DEBUG")).toBeNull();
  });

  it("does not render for a user", async () => {
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: false });
    expect(screen.queryByText("DEBUG")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// The debug request is per turn, in the chat frame
// ---------------------------------------------------------------------------

function debugSwitch(): HTMLElement {
  return screen.getByText("DEBUG").parentElement?.querySelector('[role="switch"]') as HTMLElement;
}

async function sendMessage(text: string) {
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  const before = ws.sentFrames.length;
  const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: text } });
  const send = screen.getByLabelText("Send");
  await waitFor(() => expect(send).toBeEnabled());
  await act(async () => {
    send.click();
  });
  await waitFor(() => expect(ws.sentFrames.length).toBe(before + 1));
  return ws.sentFrames[before];
}

/** Ends the turn in flight so the composer takes the next message. */
async function finishTurn(text = "ok") {
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerFrame({ type: "response", content: text });
  });
}

describe("ChatScreen — debug is requested per turn in the chat frame", () => {
  afterEach(() => {
    window.localStorage.removeItem("collhive.user-settings");
  });

  it("never puts debug in the connect URL", async () => {
    window.localStorage.setItem("collhive.user-settings", JSON.stringify({ debugView: true }));
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: true });
    expect(FakeWebSocket.lastInstance?.url).not.toContain("debug");
  });

  it("flipping the switch mid-session makes the NEXT frame carry debug: true, on the same socket", async () => {
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: true });
    const socket = FakeWebSocket.lastInstance;

    const first = await sendMessage("before");
    expect(first.debug).toBeUndefined();
    await finishTurn();

    fireEvent.click(debugSwitch());
    await waitFor(() => expect(debugSwitch().getAttribute("aria-checked")).toBe("true"));

    const second = await sendMessage("after");
    expect(second.debug).toBe(true);
    expect(FakeWebSocket.lastInstance).toBe(socket);
    expect(FakeWebSocket.instances).toBe(1);
  });

  it("never asks for debug without the grant, even with the stored setting on", async () => {
    window.localStorage.setItem("collhive.user-settings", JSON.stringify({ debugView: true }));
    await renderWithMe({ role: "admin", is_dev_seed: true, can_debug: false });
    const frame = await sendMessage("hello");
    expect(frame.debug).toBeUndefined();
  });

  it("renders the debug payload block only for a caller holding the grant", async () => {
    window.localStorage.setItem("collhive.user-settings", JSON.stringify({ debugView: true }));
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: true });
    await sendMessage("hello");
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "trace_event",
        event_type: "llm_request_payload",
        sequence: 1,
        actor: "subagent",
        payload: {
          agent_purpose: "tool_loop",
          actor: "subagent",
          model_display_name: "Claude X",
        },
      });
    });
    await finishTurn();
    expect(await screen.findByText(/Context sent · Persona run · Claude X/)).toBeTruthy();
  });

  it("masks the debug payload block for a caller without the grant, even with the setting on", async () => {
    window.localStorage.setItem("collhive.user-settings", JSON.stringify({ debugView: true }));
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: false });
    await sendMessage("hello");
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerFrame({
        type: "trace_event",
        event_type: "llm_request_payload",
        sequence: 1,
        actor: "subagent",
        payload: {
          agent_purpose: "tool_loop",
          actor: "subagent",
          model_display_name: "Claude X",
        },
      });
    });
    await finishTurn("answered");
    await screen.findByText("answered");
    expect(screen.queryByText(/Context sent/)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// The persona card's Tools section needs the grant AND the DEBUG switch on
// ---------------------------------------------------------------------------

async function openPersonaCard() {
  // A lone persona is pre-selected, so its card may already be open.
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: /^(Expand|Collapse) persona Sales Ops$/ })
    ).toBeTruthy()
  );
  const row = screen.queryByRole("button", { name: "Expand persona Sales Ops" });
  if (row) fireEvent.click(row);
  await screen.findByRole("button", { name: "Collapse persona Sales Ops" });
}

describe("ChatScreen — the Workforce Tools section follows can_debug and DEBUG", () => {
  afterEach(() => {
    window.localStorage.removeItem("collhive.user-settings");
  });

  it("shows nothing for a stored debugView without the grant", async () => {
    window.localStorage.setItem("collhive.user-settings", JSON.stringify({ debugView: true }));
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: false });
    await openPersonaCard();
    expect(screen.queryByTestId("workforce-tools")).toBeNull();
  });

  it("shows nothing with the grant while DEBUG is off; the switch adds and removes it live", async () => {
    await renderWithMe({ role: "user", is_dev_seed: false, can_debug: true });
    await openPersonaCard();
    expect(screen.queryByTestId("workforce-tools")).toBeNull();

    fireEvent.click(debugSwitch());
    await waitFor(() => expect(screen.getByTestId("workforce-tools")).toBeInTheDocument());

    fireEvent.click(debugSwitch());
    await waitFor(() => expect(screen.queryByTestId("workforce-tools")).toBeNull());
  });
});
