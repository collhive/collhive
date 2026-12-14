/**
 * Sociable tests for useChatEngine — the skills_changed signal.
 *
 * Reuses the exact same harness as useChatEngine.test.tsx:
 *   - real hook + real PlatformAdapter
 *   - FakeWebSocket as the only mocked seam
 *   - fetch faked for the init() calls (getTenantConfig, getMe)
 *
 * Each test boots the hook (WS open), starts a turn, then pushes the closing frame
 * through the fake socket and asserts whether `onSkillsChanged` ran.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket — identical to the one in useChatEngine.test.tsx
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: unknown[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      this.sentFrames.push(data);
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    const event = new MessageEvent("message", {
      data: JSON.stringify(frame),
    });
    this.onmessage?.(event);
  }

  triggerClose(code = 1000) {
    const event = new CloseEvent("close", { code, wasClean: code === 1000 });
    this.onclose?.(event);
  }
}

// ---------------------------------------------------------------------------
// Minimal adapter builder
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

// ---------------------------------------------------------------------------
// Fake fetch — minimal valid responses for the three init() HTTP calls
// ---------------------------------------------------------------------------

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL): Promise<Response> => {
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
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            id: "user-1",
            email: "user@example.com",
            display_name: "Test User",
            role: "user",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Test wrapper
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

// ---------------------------------------------------------------------------
// Boot helper — waits until WS is open and returns the hook result + ws handle
// ---------------------------------------------------------------------------

async function bootHook(adapter: PlatformAdapter, opts?: Parameters<typeof useChatEngine>[1]) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut, opts), {
    wrapper: wrapper(adapter),
  });

  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, onSignOut, ws };
}

// ---------------------------------------------------------------------------
// Helper — start a turn by setting inputText and calling handleSend,
// then wait until the turn appears in the turns list.
// ---------------------------------------------------------------------------

async function startTurn(
  result: ReturnType<typeof renderHook<ReturnType<typeof useChatEngine>, unknown>>["result"]
) {
  await act(async () => {
    result.current.setInputText("hello");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await waitFor(() => expect(result.current.turns).toHaveLength(1));
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.lastInstance = null;
  globalThis.fetch = makeFakeFetch();
});

afterEach(() => {
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("useChatEngine — skills_changed on the closing frame", () => {
  it("a response frame with skills_changed refetches the skills lists once", async () => {
    const onSkillsChanged = vi.fn();
    const onTurnComplete = vi.fn();
    const { result, ws } = await bootHook(makeAdapter(), { onSkillsChanged, onTurnComplete });
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Taught.", skills_changed: true });
    });

    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(onSkillsChanged).toHaveBeenCalledTimes(1);
    expect(onTurnComplete).toHaveBeenCalledTimes(1);
  });

  it("an ordinary response does not", async () => {
    const onSkillsChanged = vi.fn();
    const { result, ws } = await bootHook(makeAdapter(), { onSkillsChanged });
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({ type: "response", content: "Hi.", skills_changed: false });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));
    expect(onSkillsChanged).not.toHaveBeenCalled();
  });

  it("an error frame after a skill write refreshes too", async () => {
    const onSkillsChanged = vi.fn();
    const { result, ws } = await bootHook(makeAdapter(), { onSkillsChanged });
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({
        type: "error",
        code: "llm_transient",
        detail: "Try again.",
        skills_changed: true,
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("error"));
    expect(onSkillsChanged).toHaveBeenCalledTimes(1);
  });

  it("a pause frame after a skill write refreshes too", async () => {
    const onSkillsChanged = vi.fn();
    const { result, ws } = await bootHook(makeAdapter(), { onSkillsChanged });
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({
        type: "needs_credential",
        mcp_server_id: "s1",
        mcp_server_name: "Depot",
        credential_scheme: "bearer",
        skills_changed: true,
      });
    });
    await waitFor(() => expect(result.current.turns[0].status).toBe("needs_credential"));
    expect(onSkillsChanged).toHaveBeenCalledTimes(1);
  });

  it("a consent pause after a skill write refreshes too", async () => {
    const onSkillsChanged = vi.fn();
    const { result, ws } = await bootHook(makeAdapter(), { onSkillsChanged });
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({
        type: "needs_consent",
        mcp_server_id: "s1",
        mcp_server_name: "CRM",
        reason: "initial",
        authorize_url: "https://idp.example/authorize",
        skills_changed: true,
      });
    });
    await waitFor(() => expect(onSkillsChanged).toHaveBeenCalledTimes(1));
  });
});
