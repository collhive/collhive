/**
 * Sociable tests for useChatEngine — tool_image frame handling.
 *
 * Reuses the exact same harness as useChatEngine.test.tsx:
 *   - real hook + real PlatformAdapter
 *   - FakeWebSocket as the only mocked seam
 *   - fetch faked for the init() calls (getTenantConfig, getMe)
 *
 * Each test boots the hook (WS open), triggers handleSend to start a turn, then
 * pushes tool_image frames through the fake socket and asserts on result.current.turns.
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

async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut), {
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

describe("useChatEngine — tool_image frame handling", () => {
  it("single tool_image frame adds one entry to the active turn's toolImages", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({ type: "tool_image", data: "aGVsbG8=", media_type: "image/jpeg" });
    });

    await waitFor(() => {
      const images = result.current.turns[0].toolImages;
      expect(images).toHaveLength(1);
    });

    const images = result.current.turns[0].toolImages ?? [];
    expect(images[0].data).toBe("aGVsbG8=");
    expect(images[0].media_type).toBe("image/jpeg");
  });

  it("tool_image frame without media_type defaults to 'image/png'", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);

    await act(async () => {
      // No media_type field
      ws.triggerFrame({ type: "tool_image", data: "bm9taW1l" });
    });

    await waitFor(() => {
      const images = result.current.turns[0].toolImages;
      expect(images).toHaveLength(1);
    });

    expect(result.current.turns[0].toolImages?.[0].media_type).toBe("image/png");
  });

  it("two tool_image frames accumulate on the same turn in order", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);

    await act(async () => {
      ws.triggerFrame({ type: "tool_image", data: "Zmlyc3Q=", media_type: "image/png" });
      ws.triggerFrame({ type: "tool_image", data: "c2Vjb25k", media_type: "image/webp" });
    });

    await waitFor(() => {
      const images = result.current.turns[0].toolImages;
      expect(images).toHaveLength(2);
    });

    const images = result.current.turns[0].toolImages ?? [];
    expect(images[0].data).toBe("Zmlyc3Q=");
    expect(images[1].data).toBe("c2Vjb25k");
  });

  it("tool_image arriving before any send (no active turn) is silently ignored", async () => {
    const { result, ws } = await bootHook(makeAdapter());

    // Push a tool_image frame before any handleSend — currentTurnIdRef is null
    await act(async () => {
      ws.triggerFrame({ type: "tool_image", data: "aGVsbG8=", media_type: "image/png" });
    });

    // Give React state a tick to settle
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    // No turns were created, nothing threw
    expect(result.current.turns).toHaveLength(0);
  });

  it("tool_image arriving after the turn's response frame (cleared ref) is ignored", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await startTurn(result);

    // Send the terminal response frame — clears currentTurnIdRef
    await act(async () => {
      ws.triggerFrame({ type: "response", content: "done" });
    });

    await waitFor(() => expect(result.current.turns[0].status).toBe("done"));

    // Now push a tool_image — the turn is already closed
    await act(async () => {
      ws.triggerFrame({ type: "tool_image", data: "bGF0ZQ==", media_type: "image/png" });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    // toolImages on the completed turn should remain undefined / empty
    const images = result.current.turns[0].toolImages;
    expect(images == null || images.length === 0).toBe(true);
  });
});
